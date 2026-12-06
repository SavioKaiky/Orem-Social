"""Regras de cobrança. Todas as funções aceitam `now`/`paid_at` para serem testáveis."""
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from members.models import BeneficiaryProfile, BeneficiaryStatus

from .models import (
    ConsultationAuthorization,
    Notification,
    NotificationKind,
    Payment,
    PaymentMethod,
    PaymentPurpose,
    PaymentStatus,
    PricingConfig,
    Subscription,
    UnidentifiedPayment,
)
from .providers import get_provider
from .rules import (
    CHARGE_EXPIRATION_HOURS,
    CYCLE_DAYS,
    DUE_SOON_DAYS,
    GRACE_DAYS,
    RENEWAL_WINDOW_DAYS,
)


class BillingError(Exception):
    """Erro de regra de negócio, com mensagem pronta para o usuário."""


def get_subscription(beneficiary):
    subscription, _ = Subscription.objects.get_or_create(beneficiary=beneficiary)
    return subscription


def monthly_amount(beneficiary, on=None):
    """Valor da mensalidade com os dependentes ativos no momento da cobrança."""
    count = beneficiary.dependents.filter(is_active=True).count()
    return PricingConfig.current(on).total_for(count), count


def can_renew(subscription, now=None):
    """A cobrança só pode ser gerada nos últimos dias do ciclo (ou se nunca pagou/estourou o prazo)."""
    now = now or timezone.now()
    if subscription.covered_until is None:
        return True
    return now >= subscription.covered_until - timedelta(days=RENEWAL_WINDOW_DAYS)


@transaction.atomic
def create_contribution_charge(beneficiary, now=None):
    now = now or timezone.now()
    # Trava a assinatura para duas chamadas simultâneas não gerarem duas cobranças
    subscription = Subscription.objects.select_for_update().get(pk=get_subscription(beneficiary).pk)
    if not can_renew(subscription, now):
        opens_at = timezone.localtime(subscription.covered_until - timedelta(days=RENEWAL_WINDOW_DAYS))
        raise BillingError(
            f"Sua contribuição está em dia. A próxima cobrança poderá ser gerada a partir de {opens_at:%d/%m/%Y}."
        )
    pending = Payment.objects.filter(
        beneficiary=beneficiary,
        purpose=PaymentPurpose.CONTRIBUTION,
        status=PaymentStatus.PENDING,
        expires_at__gt=now,
    ).first()
    if pending:
        return pending

    amount, dependents_count = monthly_amount(beneficiary)
    txid = uuid.uuid4().hex
    expires_at = now + timedelta(hours=CHARGE_EXPIRATION_HOURS)
    charge = get_provider().create_charge(
        txid=txid, amount=amount, description="Contribuição mensal Orem Social", expires_at=expires_at
    )
    return Payment.objects.create(
        beneficiary=beneficiary,
        purpose=PaymentPurpose.CONTRIBUTION,
        method=PaymentMethod.PIX_MANUAL,
        amount=amount,
        dependents_count=dependents_count,
        txid=charge.txid,
        pix_copy_paste=charge.copy_paste,
        expires_at=expires_at,
    )


def _record_unidentified(txid, end_to_end_id, amount, reason):
    return UnidentifiedPayment.objects.get_or_create(
        end_to_end_id=end_to_end_id,
        defaults={"txid": txid or "", "amount": amount, "reason": reason},
    )


@transaction.atomic
def confirm_payment(*, txid, end_to_end_id, amount, paid_at):
    """
    Confirma um PIX recebido. É idempotente: o banco pode repetir o webhook sem efeito duplicado.
    Devolve o pagamento, ou None se o PIX não casou com nenhuma cobrança.
    """
    # Serialize consultation confirmations with charge recovery and authorization.
    # Always acquire the subscription before the payment for consultation flows.
    candidate = Payment.objects.filter(txid=txid).values("beneficiary_id", "purpose").first() if txid else None
    if candidate and candidate["purpose"] == PaymentPurpose.CONSULTATION:
        beneficiary = BeneficiaryProfile.objects.get(pk=candidate["beneficiary_id"])
        Subscription.objects.select_for_update().get(pk=get_subscription(beneficiary).pk)
    payment = Payment.objects.select_for_update().filter(txid=txid).first() if txid else None
    if payment is None:
        _record_unidentified(txid, end_to_end_id, amount, "Cobrança não encontrada para o txid informado.")
        return None
    if payment.status == PaymentStatus.PAID:
        return payment
    if amount != payment.amount:
        unidentified, created = _record_unidentified(
            txid, end_to_end_id, amount, "Valor pago diferente do valor cobrado."
        )
        if created:
            Notification.objects.get_or_create(
                dedupe_key=f"unidentified-payment-{unidentified.pk}",
                defaults={
                    "user": payment.beneficiary.user,
                    "kind": NotificationKind.UNIDENTIFIED_PAYMENT,
                    "title": "Não identificamos seu pagamento",
                    "body": (
                        "Recebemos um PIX, mas o valor não corresponde à cobrança. "
                        "Nossa equipe vai verificar. Se necessário, entre em contato com a administração."
                    ),
                },
            )
        return None

    payment.status = PaymentStatus.PAID
    payment.paid_at = paid_at
    payment.paid_amount = amount
    payment.end_to_end_id = end_to_end_id
    payment.save()
    if payment.purpose == PaymentPurpose.CONTRIBUTION:
        _extend_coverage(payment.beneficiary, paid_at)
    return payment


def _extend_coverage(beneficiary, paid_at):
    """
    Pagou até o prazo máximo: o ciclo continua (soma 30 dias ao vencimento anterior).
    Passou do prazo: o ciclo reinicia na data do pagamento e a carência recomeça.
    """
    subscription = Subscription.objects.select_for_update().get(pk=get_subscription(beneficiary).pk)
    if subscription.covered_until is not None and paid_at <= subscription.grace_deadline:
        start = subscription.covered_until
    else:
        start = paid_at
        subscription.streak_started_at = paid_at
    subscription.covered_until = start + timedelta(days=CYCLE_DAYS)
    subscription.save()

    beneficiary.status = BeneficiaryStatus.ACTIVE
    beneficiary.save(update_fields=["status", "updated_at"])


def reconcile_pending_payments(now=None):
    """Consulta o banco sobre cobranças pendentes, para o caso de o webhook ter falhado."""
    now = now or timezone.now()
    provider = get_provider()
    confirmed = 0
    for payment in Payment.objects.filter(status=PaymentStatus.PENDING, expires_at__gt=now):
        event = provider.get_payment(payment.txid)
        if event and confirm_payment(
            txid=payment.txid,
            end_to_end_id=event.end_to_end_id,
            amount=event.amount,
            paid_at=event.paid_at,
        ):
            confirmed += 1
    return confirmed


@transaction.atomic
def run_status_sync(now=None):
    """Inativa quem passou do prazo, avisa vencimentos e expira cobranças antigas."""
    now = now or timezone.now()

    cutoff = now - timedelta(days=GRACE_DAYS)
    lapsed = BeneficiaryProfile.objects.filter(
        status=BeneficiaryStatus.ACTIVE, subscription__covered_until__lt=cutoff
    ).select_related("user", "subscription")
    deactivated = 0
    for beneficiary in lapsed:
        beneficiary.status = BeneficiaryStatus.INACTIVE
        beneficiary.save(update_fields=["status", "updated_at"])
        Notification.objects.get_or_create(
            dedupe_key=f"overdue-{beneficiary.pk}-{beneficiary.subscription.covered_until:%Y%m%d}",
            defaults={
                "user": beneficiary.user,
                "kind": NotificationKind.OVERDUE,
                "title": "Pagamento não identificado",
                "body": (
                    "Não identificamos o pagamento da sua contribuição em até 5 dias após o vencimento. "
                    "Seus benefícios foram suspensos. Contribua novamente para reativar; a carência recomeça."
                ),
            },
        )
        deactivated += 1

    reminders = 0
    due_soon = Subscription.objects.filter(
        beneficiary__status=BeneficiaryStatus.ACTIVE,
        covered_until__gt=now,
        covered_until__lte=now + timedelta(days=DUE_SOON_DAYS),
    ).select_related("beneficiary__user")
    for subscription in due_soon:
        _, created = Notification.objects.get_or_create(
            dedupe_key=f"due-soon-{subscription.beneficiary_id}-{subscription.covered_until:%Y%m%d}",
            defaults={
                "user": subscription.beneficiary.user,
                "kind": NotificationKind.DUE_SOON,
                "title": "Sua contribuição vence em breve",
                "body": "Pague até o vencimento para manter seus benefícios e a contagem da carência.",
            },
        )
        reminders += int(created)

    expired = Payment.objects.filter(status=PaymentStatus.PENDING, expires_at__lt=now).update(
        status=PaymentStatus.EXPIRED
    )
    return {"deactivated": deactivated, "reminders": reminders, "expired_charges": expired}

@transaction.atomic
def create_consultation_charge(beneficiary, *, patient_kind, patient_id, now=None):
    from decimal import Decimal
    now = now or timezone.now()
    subscription = Subscription.objects.select_for_update().get(pk=get_subscription(beneficiary).pk)
    if not subscription.telemedicine_eligible(now):
        raise BillingError("Regularize sua contribuição para acessar a telemedicina.")
    dependent = None
    if patient_kind == "holder" and patient_id == beneficiary.pk:
        pass
    elif patient_kind == "dependent":
        dependent = beneficiary.dependents.filter(pk=patient_id).first()
        if dependent is None:
            raise BillingError("Paciente não pertence ao grupo familiar.")
    else:
        raise BillingError("Paciente inválido.")
    # Recover a confirmed consultation before issuing another charge, even
    # if the family has since become exempt.
    paid = Payment.objects.filter(
        beneficiary=beneficiary, purpose=PaymentPurpose.CONSULTATION,
        consultation_dependent=dependent, status=PaymentStatus.PAID,
        amount=20, paid_amount=20, paid_at__isnull=False,
    ).exclude(pk__in=ConsultationAuthorization.objects.filter(
        consumed_at__isnull=False, payment_id__isnull=False,
    ).values('payment_id')).order_by('paid_at', 'pk').first()
    if paid is not None:
        return paid
    count = beneficiary.dependents.count()
    if count >= 3:
        return None
    pending = Payment.objects.filter(
        beneficiary=beneficiary, purpose=PaymentPurpose.CONSULTATION,
        consultation_dependent=dependent, status=PaymentStatus.PENDING,
        expires_at__gt=now,
    ).first()
    if pending:
        return pending
    amount = Decimal("20.00")
    expires_at = now + timedelta(hours=CHARGE_EXPIRATION_HOURS)
    charge = get_provider().create_charge(txid=uuid.uuid4().hex, amount=amount,
        description="Consulta de telemedicina Orem Social", expires_at=expires_at)
    return Payment.objects.create(beneficiary=beneficiary, purpose=PaymentPurpose.CONSULTATION,
        consultation_dependent=dependent, method=PaymentMethod.PIX_MANUAL, amount=amount,
        dependents_count=count, txid=charge.txid, pix_copy_paste=charge.copy_paste,
        expires_at=expires_at)


@transaction.atomic
def authorize_consultation(beneficiary, *, patient_kind, patient_id, payment_id=None):
    now = timezone.now()
    subscription = Subscription.objects.select_for_update().get(pk=get_subscription(beneficiary).pk)
    if not subscription.telemedicine_eligible(now):
        raise BillingError("Regularize sua contribuição para acessar a telemedicina.")
    dependent = None
    if patient_kind == "dependent":
        dependent = beneficiary.dependents.filter(pk=patient_id).first()
        if dependent is None:
            raise BillingError("Paciente não pertence ao grupo familiar.")
    elif patient_kind != "holder" or patient_id != beneficiary.pk:
        raise BillingError("Paciente inválido.")
    payment = None
    if payment_id is not None or beneficiary.dependents.count() < 3:
        payment = Payment.objects.select_for_update().filter(
            pk=payment_id, beneficiary=beneficiary, consultation_dependent=dependent,
            purpose=PaymentPurpose.CONSULTATION, status=PaymentStatus.PAID,
            amount=20, paid_amount=20, paid_at__isnull=False,
        ).first()
        if payment is None:
            raise BillingError("Confirme o pagamento da consulta deste paciente.")
        existing = ConsultationAuthorization.objects.filter(payment=payment).first()
        if existing:
            if existing.consumed_at is not None:
                raise BillingError("Pagamento já utilizado.")
            if existing.expires_at <= now:
                existing.token = uuid.uuid4()
                existing.expires_at = now + timedelta(minutes=10)
                existing.save(update_fields=["token", "expires_at"])
            return existing
    return ConsultationAuthorization.objects.create(
        beneficiary=beneficiary, dependent=dependent, payment=payment,
        expires_at=now + timedelta(minutes=10),
    )


@transaction.atomic
def consume_consultation_authorization(beneficiary, token):
    now = timezone.now()
    subscription = Subscription.objects.select_for_update().get(pk=get_subscription(beneficiary).pk)
    if not subscription.telemedicine_eligible(now):
        raise BillingError("Regularize sua contribuição para acessar a telemedicina.")
    authorization = ConsultationAuthorization.objects.select_for_update().filter(
        beneficiary=beneficiary, token=token, consumed_at__isnull=True, expires_at__gt=now,
    ).first()
    if authorization is None:
        raise BillingError("Autorização inválida, expirada ou já utilizada.")
    if authorization.dependent_id and not beneficiary.dependents.filter(pk=authorization.dependent_id).exists():
        raise BillingError("Paciente não pertence ao grupo familiar.")
    if authorization.payment_id is None and beneficiary.dependents.count() < 3:
        raise BillingError("O grupo familiar não possui mais isenção.")
    authorization.consumed_at = now
    authorization.save(update_fields=["consumed_at"])
    return authorization
