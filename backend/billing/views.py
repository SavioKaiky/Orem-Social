from datetime import datetime, time, timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.db.models import Sum
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from members.permissions import CanViewReports

from .models import CARENCE_MONTHS, Notification, Payment, PaymentPurpose, PaymentStatus, PricingConfig
from .permissions import CanReadPayments, IsBeneficiary
from .providers import get_provider
from .rules import CARENCE_DAYS
from .serializers import NotificationSerializer, PaymentSerializer
from .services import (
    BillingError,
    authorize_consultation,
    consume_consultation_authorization,
    can_renew,
    confirm_payment,
    create_contribution_charge,
    create_consultation_charge,
    get_subscription,
    monthly_amount,
)
from .texts import PAYMENT_METHODS


class PricingView(APIView):
    """Valores vigentes da contribuição (público, para mostrar antes do cadastro)."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        pricing = PricingConfig.current()
        return Response(
            {
                "valid_from": pricing.valid_from,
                "minimum_wage": pricing.minimum_wage,
                "holder_amount": pricing.holder_amount,
                "dependent_amount": pricing.dependent_amount,
            }
        )


class PaymentMethodsView(APIView):
    """Formas de pagamento da mensalidade, com o texto explicativo exibido no app."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        data = [
            {**method, "available": method["code"] != "pix_automatic" or settings.PIX_AUTOMATIC_ENABLED}
            for method in PAYMENT_METHODS
        ]
        return Response(data)


class BillingSummaryView(APIView):
    """Situação de pagamento do beneficiário logado."""

    permission_classes = [IsBeneficiary]

    def get(self, request):
        beneficiary = request.user.beneficiary_profile
        subscription = get_subscription(beneficiary)
        now = timezone.now()
        amount, dependents_count = monthly_amount(beneficiary)
        return Response(
            {
                "status": beneficiary.status,
                "covered_until": subscription.covered_until,
                "grace_deadline": subscription.grace_deadline,
                "is_current": subscription.is_current(now),
                "telemedicine_eligible": subscription.telemedicine_eligible(now),
                "carence_met": subscription.carence_met(now),
                "carence_days": CARENCE_DAYS,
                "carence_months": CARENCE_MONTHS,
                "can_renew": can_renew(subscription, now),
                "next_amount": amount,
                "dependents_count": dependents_count,
            }
        )


class ChargeCreateView(APIView):
    """Gera (ou reaproveita) a cobrança PIX da contribuição mensal."""

    permission_classes = [IsBeneficiary]

    def post(self, request):
        try:
            payment = create_contribution_charge(request.user.beneficiary_profile)
        except BillingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PaymentSerializer(payment).data, status=status.HTTP_201_CREATED)


class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PaymentSerializer
    permission_classes = [CanReadPayments]

    def get_queryset(self):
        queryset = Payment.objects.all()
        if getattr(self, "swagger_fake_view", False):
            return queryset.none()
        if self.request.user.role == Role.BENEFICIARY:
            queryset = queryset.filter(beneficiary__user=self.request.user)
        elif self.request.user.role == Role.WORKER:
            queryset = queryset.filter(beneficiary__worker__user=self.request.user)
        return queryset

    @action(detail=False, methods=["get"], url_path="monthly-revenue", permission_classes=[CanViewReports])
    def monthly_revenue(self, request):
        """Total de contribuições recebidas no mês civil corrente."""
        month_start = timezone.localdate().replace(day=1)
        next_month_start = (month_start + timedelta(days=31)).replace(day=1)
        start = timezone.make_aware(datetime.combine(month_start, time.min))
        end = timezone.make_aware(datetime.combine(next_month_start, time.min))
        total = self.get_queryset().filter(
            purpose=PaymentPurpose.CONTRIBUTION,
            status=PaymentStatus.PAID,
            paid_at__gte=start,
            paid_at__lt=end,
        ).aggregate(total=Sum("paid_amount", default=0))["total"]
        return Response({"month": month_start.strftime("%Y-%m"), "total": format(total, ".2f")})


class NotificationViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Notification.objects.none()
        return Notification.objects.filter(user=self.request.user)

    @action(detail=False, methods=["post"], url_path="mark-all-read")
    def mark_all_read(self, request):
        updated = self.get_queryset().filter(read_at__isnull=True).update(read_at=timezone.now())
        return Response({"updated": updated})


class PixWebhookView(APIView):
    """Recebe a confirmação de PIX do banco. Protegido por segredo, sem login."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        provider = get_provider()
        if not provider.verify_webhook(request):
            return Response(status=status.HTTP_403_FORBIDDEN)
        events = provider.parse_webhook(request.data)
        for event in events:
            confirm_payment(
                txid=event.txid,
                end_to_end_id=event.end_to_end_id,
                amount=event.amount,
                paid_at=event.paid_at,
            )
        return Response({"processed": len(events)})


class DevSimulatePaymentView(APIView):
    """Só em desenvolvimento com o provedor simulado: marca uma cobrança como paga."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not (settings.DEBUG and settings.PIX_PROVIDER == "fake"):
            raise Http404
        payment = get_object_or_404(Payment, txid=request.data.get("txid"), beneficiary__user=request.user)
        confirm_payment(
            txid=payment.txid,
            end_to_end_id=f"E{uuid4().hex}",
            amount=payment.amount,
            paid_at=timezone.now(),
        )
        payment.refresh_from_db()
        return Response(PaymentSerializer(payment).data)

class TelemedicineOptionsView(APIView):
    """Composição familiar e preço por consulta, calculados no servidor."""

    permission_classes = [IsBeneficiary]

    def get(self, request):
        beneficiary = request.user.beneficiary_profile
        dependents = list(beneficiary.dependents.order_by("full_name", "pk"))
        family_size = 1 + len(dependents)
        eligible = get_subscription(beneficiary).telemedicine_eligible(timezone.now())
        return Response({
            "eligible": eligible,
            "family_size": family_size,
            "fee_exempt": family_size >= 4,
            "consultation_fee": "0.00" if family_size >= 4 else "20.00",
            "patients": [
                {"kind": "holder", "id": beneficiary.pk, "full_name": beneficiary.user.full_name},
                *[{"kind": "dependent", "id": dep.pk, "full_name": dep.full_name} for dep in dependents],
            ],
        }, headers={"Cache-Control": "no-store"})


class TelemedicineChargeView(APIView):
    permission_classes = [IsBeneficiary]

    def post(self, request):
        kind = request.data.get("patient_kind")
        patient_id = request.data.get("patient_id")
        if kind not in ("holder", "dependent") or type(patient_id) is not int or not 0 < patient_id <= 9223372036854775807:
            return Response({"detail": "Selecione um paciente válido."}, status=400)
        try:
            payment = create_consultation_charge(request.user.beneficiary_profile,
                patient_kind=kind, patient_id=patient_id)
        except BillingError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response({"fee_exempt": payment is None, "patient_kind": kind,
            "patient_id": patient_id, "payment": PaymentSerializer(payment).data if payment else None},
            headers={"Cache-Control": "no-store"})


class TelemedicineAuthorizationView(APIView):
    permission_classes = [IsBeneficiary]

    def post(self, request):
        kind = request.data.get("patient_kind")
        patient_id = request.data.get("patient_id")
        payment_id = request.data.get("payment_id")
        valid_id = lambda value: type(value) is int and 0 < value <= 9223372036854775807
        if kind not in ("holder", "dependent") or not valid_id(patient_id) or (payment_id is not None and not valid_id(payment_id)):
            return Response({"detail": "Paciente ou pagamento inválido."}, status=400)
        try:
            authorization = authorize_consultation(request.user.beneficiary_profile,
                patient_kind=kind, patient_id=patient_id, payment_id=payment_id)
        except BillingError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response({"token": str(authorization.token), "expires_at": authorization.expires_at.isoformat()},
                        headers={"Cache-Control": "no-store"})


class TelemedicineAccessView(APIView):
    """Entrega o ambiente simulado apenas a beneficiários elegíveis em desenvolvimento."""

    permission_classes = [IsBeneficiary]

    def post(self, request):
        subscription = get_subscription(request.user.beneficiary_profile)
        if not subscription.telemedicine_eligible(timezone.now()):
            return Response({"detail": "Regularize sua contribuição para acessar a telemedicina."}, status=403)
        if not settings.DEBUG:
            return Response({"detail": "Prestador de telemedicina ainda não configurado."}, status=503)
        try:
            token = UUID(str(request.data.get("token")))
            consume_consultation_authorization(request.user.beneficiary_profile, token)
        except (ValueError, BillingError) as exc:
            return Response({"detail": str(exc) if isinstance(exc, BillingError) else "Informe uma autorização válida."}, status=403)
        return Response({"mode": "simulated", "html": TELEMEDICINE_DEMO_HTML}, headers={"Cache-Control": "no-store"})


TELEMEDICINE_DEMO_HTML = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Telemedicina simulada</title>
<style>body{font:16px system-ui,sans-serif;background:#f5f7fa;color:#243447;padding:24px}main{background:white;padding:24px;border-radius:16px}h1{font-size:24px}strong{color:#875600}</style>
</head><body><main><strong>Ambiente simulado</strong><h1>Atendimento médico online</h1>
<p>Acesso autorizado pelo Orem.</p><p>Esta página demonstra a integração com o prestador. Nenhuma consulta será realizada e nenhum dado médico será solicitado.</p>
<details><summary>Simular início do atendimento</summary><p>Fluxo de acesso concluído com sucesso. Aguarde a integração oficial.</p></details>
</main></body></html>"""
