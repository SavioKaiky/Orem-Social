from datetime import datetime, timedelta, timezone as utc_timezone
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import Role
from billing.models import (
    ConsultationAuthorization,
    Notification,
    NotificationKind,
    Payment,
    PaymentPurpose,
    PaymentStatus,
    Subscription,
    UnidentifiedPayment,
)
from billing.services import create_contribution_charge
from members.models import BeneficiaryStatus, Dependent, Relationship

WEBHOOK = "/api/billing/webhook/pix/"


def _webhook_body(payment, amount=None, e2e="E2026110912000000000000001"):
    return {
        "pix": [
            {
                "endToEndId": e2e,
                "txid": payment.txid,
                "valor": str(amount or payment.amount),
                "horario": timezone.now().isoformat(),
            }
        ]
    }


def test_payment_methods_highlight_automatic(api_client, make_beneficiary):
    api_client.force_authenticate(make_beneficiary().user)
    data = api_client.get("/api/billing/payment-methods/").data
    automatic = next(m for m in data if m["code"] == "pix_automatic")
    manual = next(m for m in data if m["code"] == "pix_manual")
    assert automatic["recommended"] is True and manual["recommended"] is False
    assert automatic["available"] is False  # só liga quando o BB confirmar o acesso
    assert manual["available"] is True


def test_beneficiary_generates_charge(api_client, make_beneficiary):
    api_client.force_authenticate(make_beneficiary().user)
    first = api_client.post("/api/billing/charges/")
    second = api_client.post("/api/billing/charges/")
    assert first.status_code == 201
    assert first.data["status"] == "pending"
    assert first.data["amount"] == "32.42"
    assert first.data["pix_copy_paste"].startswith("FAKE-PIX")
    assert second.data["txid"] == first.data["txid"]


@pytest.mark.parametrize("role", [Role.WORKER, Role.BISHOP, Role.ADMIN, Role.PROVIDER])
def test_only_beneficiary_generates_charge(api_client, make_user, role):
    api_client.force_authenticate(make_user(role))
    assert api_client.post("/api/billing/charges/").status_code == 403


def test_billing_summary_before_first_payment(api_client, make_beneficiary):
    api_client.force_authenticate(make_beneficiary().user)
    data = api_client.get("/api/billing/me/").data
    assert data["status"] == BeneficiaryStatus.PENDING
    assert data["is_current"] is False
    assert data["telemedicine_eligible"] is False
    assert data["can_renew"] is True
    assert data["next_amount"] == Decimal("32.42")


def test_webhook_confirms_payment_and_activates(api_client, make_beneficiary, settings):
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    payment = create_contribution_charge(beneficiary)
    response = api_client.post(f"{WEBHOOK}?hmac=segredo", _webhook_body(payment), format="json")
    assert response.status_code == 200
    payment.refresh_from_db()
    beneficiary.refresh_from_db()
    assert payment.status == PaymentStatus.PAID
    assert beneficiary.status == BeneficiaryStatus.ACTIVE

    api_client.force_authenticate(beneficiary.user)
    data = api_client.get("/api/billing/me/").data
    assert data["is_current"] is True
    assert data["telemedicine_eligible"] is True
    assert data["carence_met"] is False


def test_webhook_is_idempotent(api_client, make_beneficiary, settings):
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    payment = create_contribution_charge(beneficiary)
    body = _webhook_body(payment)

    api_client.post(f"{WEBHOOK}?hmac=segredo", body, format="json")
    # Busca no banco: o objeto em cache do beneficiário ainda estaria desatualizado
    covered_after_first = Subscription.objects.get(beneficiary=beneficiary).covered_until
    api_client.post(f"{WEBHOOK}?hmac=segredo", body, format="json")
    covered_after_second = Subscription.objects.get(beneficiary=beneficiary).covered_until

    assert covered_after_first is not None
    assert covered_after_second == covered_after_first
    assert Payment.objects.filter(status=PaymentStatus.PAID).count() == 1


def test_webhook_rejects_wrong_secret(api_client, make_beneficiary, settings):
    settings.PIX_WEBHOOK_SECRET = "segredo"
    payment = create_contribution_charge(make_beneficiary())
    response = api_client.post(f"{WEBHOOK}?hmac=errado", _webhook_body(payment), format="json")
    assert response.status_code == 403
    payment.refresh_from_db()
    assert payment.status == PaymentStatus.PENDING


def test_webhook_without_configured_secret_is_rejected_in_production(
    api_client, make_beneficiary, settings
):
    settings.PIX_WEBHOOK_SECRET = ""
    settings.DEBUG = False
    payment = create_contribution_charge(make_beneficiary())
    assert api_client.post(WEBHOOK, _webhook_body(payment), format="json").status_code == 403


def test_webhook_unknown_txid_is_queued_for_admin(api_client, db, settings):
    settings.PIX_WEBHOOK_SECRET = "segredo"
    body = {"pix": [{"endToEndId": "E1", "txid": "desconhecido", "valor": "32.42"}]}
    response = api_client.post(f"{WEBHOOK}?hmac=segredo", body, format="json")
    assert response.status_code == 200
    assert UnidentifiedPayment.objects.count() == 1
    assert not Notification.objects.filter(kind=NotificationKind.UNIDENTIFIED_PAYMENT).exists()


def test_webhook_wrong_amount_notifies_beneficiary_once(api_client, make_beneficiary, settings):
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    payment = create_contribution_charge(beneficiary)
    body = _webhook_body(payment, amount=Decimal("10.00"), e2e="E1")

    for _ in range(2):
        response = api_client.post(f"{WEBHOOK}?hmac=segredo", body, format="json")
        assert response.status_code == 200

    notification = Notification.objects.get(kind=NotificationKind.UNIDENTIFIED_PAYMENT)
    assert notification.user == beneficiary.user
    assert notification.title == "Não identificamos seu pagamento"
    assert Notification.objects.filter(kind=NotificationKind.UNIDENTIFIED_PAYMENT).count() == 1
    payment.refresh_from_db()
    assert payment.status == PaymentStatus.PENDING


def test_payments_list_is_scoped(api_client, make_user, make_beneficiary):
    mine = make_beneficiary()
    create_contribution_charge(mine)
    create_contribution_charge(make_beneficiary())

    api_client.force_authenticate(mine.user)
    assert api_client.get("/api/billing/payments/").data["count"] == 1
    api_client.force_authenticate(make_user(Role.ADMIN))
    assert api_client.get("/api/billing/payments/").data["count"] == 2
    api_client.force_authenticate(make_user(Role.BISHOP))
    assert api_client.get("/api/billing/payments/").data["count"] == 2
    api_client.force_authenticate(make_user(Role.WORKER))
    assert api_client.get("/api/billing/payments/").status_code == 403


def test_simulate_payment_only_in_debug(api_client, make_beneficiary, settings):
    beneficiary = make_beneficiary()
    api_client.force_authenticate(beneficiary.user)
    txid = api_client.post("/api/billing/charges/").data["txid"]

    settings.DEBUG = False
    assert api_client.post("/api/billing/dev/simulate-payment/", {"txid": txid}).status_code == 404

    settings.DEBUG = True
    response = api_client.post("/api/billing/dev/simulate-payment/", {"txid": txid})
    assert response.status_code == 200
    assert response.data["status"] == "paid"


def test_notifications_are_private(api_client, make_user):
    owner = make_user()
    other = make_user()
    Notification.objects.create(
        user=owner, kind=NotificationKind.DUE_SOON, title="t", body="b", dedupe_key="x-1"
    )
    api_client.force_authenticate(owner)
    assert api_client.get("/api/billing/notifications/").data["count"] == 1
    api_client.force_authenticate(other)
    assert api_client.get("/api/billing/notifications/").data["count"] == 0


def test_mark_all_notifications_read_only_updates_current_user(api_client, make_user):
    owner = make_user()
    other = make_user()
    owned = Notification.objects.create(
        user=owner, kind=NotificationKind.DUE_SOON, title="t", body="b", dedupe_key="x-owner"
    )
    other_notification = Notification.objects.create(
        user=other, kind=NotificationKind.DUE_SOON, title="t", body="b", dedupe_key="x-other"
    )

    api_client.force_authenticate(owner)
    response = api_client.post("/api/billing/notifications/mark-all-read/")

    assert response.status_code == 200
    assert response.data["updated"] == 1
    owned.refresh_from_db()
    other_notification.refresh_from_db()
    assert owned.read_at is not None
    assert other_notification.read_at is None



@pytest.mark.parametrize("role", [Role.BISHOP, Role.ADMIN, Role.WORKER])
def test_monthly_revenue_totals_paid_contributions_by_local_payment_date(
    api_client, make_user, make_beneficiary, monkeypatch, role
):
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 11, 14, tzinfo=utc_timezone.utc))
    user = make_user(role)
    worker = user.worker_profile if role == Role.WORKER else None
    first = make_beneficiary(worker=worker)
    second = make_beneficiary()
    november_start = datetime(2026, 11, 1, 3, tzinfo=utc_timezone.utc)
    for index, (beneficiary, purpose, status, paid_at, amount) in enumerate([
        (first, PaymentPurpose.CONTRIBUTION, PaymentStatus.PAID, november_start, Decimal("25.10")),
        (second, PaymentPurpose.CONTRIBUTION, PaymentStatus.PAID, november_start, Decimal("34.25")),
        (first, PaymentPurpose.CONTRIBUTION, PaymentStatus.PAID,
         datetime(2026, 11, 1, 2, 59, tzinfo=utc_timezone.utc), Decimal("40.00")),
        (first, PaymentPurpose.CONTRIBUTION, PaymentStatus.PAID,
         datetime(2026, 12, 1, 3, tzinfo=utc_timezone.utc), Decimal("40.00")),
        (first, PaymentPurpose.DONATION, PaymentStatus.PAID, november_start, Decimal("40.00")),
        (first, PaymentPurpose.CONTRIBUTION, PaymentStatus.PENDING, None, None),
        (first, PaymentPurpose.CONTRIBUTION, PaymentStatus.EXPIRED, None, None),
    ]):
        Payment.objects.create(
            beneficiary=beneficiary,
            purpose=purpose,
            status=status,
            amount=Decimal("40.00"),
            paid_amount=amount,
            paid_at=paid_at,
            expires_at=november_start,
            txid=f"monthly-revenue-{index}",
        )

    api_client.force_authenticate(user)
    response = api_client.get("/api/billing/payments/monthly-revenue/")
    assert response.status_code == 200
    expected_total = "25.10" if role == Role.WORKER else "59.35"
    assert response.data == {"month": "2026-11", "total": expected_total}
    if role == Role.WORKER:
        assert api_client.get("/api/billing/payments/").status_code == 403


@pytest.mark.parametrize("role", [Role.BENEFICIARY, Role.PROVIDER])
def test_monthly_revenue_denies_beneficiary_and_provider(api_client, make_user, role):
    api_client.force_authenticate(make_user(role))
    assert api_client.get("/api/billing/payments/monthly-revenue/").status_code == 403


def test_monthly_revenue_without_payments(api_client, make_user):
    api_client.force_authenticate(make_user(Role.BISHOP))
    response = api_client.get("/api/billing/payments/monthly-revenue/")
    assert response.status_code == 200
    assert response.data["total"] == "0.00"

TELEMEDICINE_ACCESS = "/api/billing/telemedicine/access/"


def test_telemedicine_access_requires_payment(api_client, make_beneficiary, settings):
    settings.DEBUG = True
    api_client.force_authenticate(make_beneficiary().user)
    assert api_client.post(TELEMEDICINE_ACCESS).status_code == 403


@pytest.mark.parametrize("role", [Role.WORKER, Role.BISHOP, Role.ADMIN, Role.PROVIDER])
def test_telemedicine_access_only_beneficiary(api_client, make_user, role):
    api_client.force_authenticate(make_user(role))
    assert api_client.post(TELEMEDICINE_ACCESS).status_code == 403


@pytest.mark.parametrize("debug, expected", [(True, 200), (False, 503)])
def test_telemedicine_access_after_payment(api_client, make_beneficiary, settings, debug, expected):
    settings.DEBUG = debug
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    payment = create_contribution_charge(beneficiary)
    assert api_client.post(f"{WEBHOOK}?hmac=segredo", _webhook_body(payment), format="json").status_code == 200
    api_client.force_authenticate(beneficiary.user)
    for i in range(3):
        Dependent.objects.create(beneficiary=beneficiary, full_name=f"Paciente {i}", birth_date="2010-01-01", relationship=Relationship.CHILD)
    authorization = api_client.post(TELEMEDICINE_AUTH, {"patient_kind": "holder", "patient_id": beneficiary.pk}, format="json")
    assert authorization.status_code == 200
    response = api_client.post(TELEMEDICINE_ACCESS, {"token": authorization.data["token"]}, format="json")
    assert response.status_code == expected
    if debug:
        assert response.data["mode"] == "simulated"
        assert "Ambiente simulado" in response.data["html"]
        assert response["Cache-Control"] == "no-store"


TELEMEDICINE_OPTIONS = "/api/billing/telemedicine/options/"


@pytest.mark.parametrize("count", [0, 1, 2, 3, 4])
def test_telemedicine_family_options(api_client, make_beneficiary, count):
    beneficiary = make_beneficiary()
    other = make_beneficiary()
    for i in range(count):
        Dependent.objects.create(beneficiary=beneficiary, full_name=f"Dependente {i}",
                                 birth_date="2010-01-01", relationship=Relationship.CHILD)
    Dependent.objects.create(beneficiary=other, full_name="Outra família",
                             birth_date="2010-01-01", relationship=Relationship.CHILD)
    api_client.force_authenticate(beneficiary.user)
    response = api_client.get(TELEMEDICINE_OPTIONS)
    assert response.status_code == 200
    assert response.data["eligible"] is False
    assert response.data["family_size"] == count + 1
    assert response.data["fee_exempt"] is (count >= 3)
    assert response.data["consultation_fee"] == ("0.00" if count >= 3 else "20.00")
    assert len(response.data["patients"]) == count + 1
    assert response.data["patients"][0]["kind"] == "holder"
    assert response.data["patients"][0]["id"] == beneficiary.pk
    assert all(p["full_name"] != "Outra família" for p in response.data["patients"])


@pytest.mark.parametrize("role", [Role.WORKER, Role.BISHOP, Role.ADMIN, Role.PROVIDER])
def test_telemedicine_options_only_beneficiary(api_client, make_user, role):
    api_client.force_authenticate(make_user(role))
    assert api_client.get(TELEMEDICINE_OPTIONS).status_code == 403


def test_telemedicine_options_eligible_after_payment(api_client, make_beneficiary, settings):
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    payment = create_contribution_charge(beneficiary)
    assert api_client.post(f"{WEBHOOK}?hmac=segredo", _webhook_body(payment), format="json").status_code == 200
    api_client.force_authenticate(beneficiary.user)
    assert api_client.get(TELEMEDICINE_OPTIONS).data["eligible"] is True


TELEMEDICINE_CHARGES = "/api/billing/telemedicine/charges/"


@pytest.mark.parametrize("count", [0, 1, 2, 3, 4])
def test_consultation_charge_family(api_client, make_beneficiary, count):
    beneficiary = make_beneficiary()
    Subscription.objects.create(beneficiary=beneficiary, covered_until=timezone.now())
    for i in range(count):
        Dependent.objects.create(beneficiary=beneficiary, full_name=f"Paciente {i}",
                                 birth_date="2010-01-01", relationship=Relationship.CHILD)
    api_client.force_authenticate(beneficiary.user)
    payload = {"patient_kind": "holder", "patient_id": beneficiary.pk}
    response = api_client.post(TELEMEDICINE_CHARGES, payload, format="json")
    assert response.status_code == 200
    assert response.data["fee_exempt"] is (count >= 3)
    if count >= 3:
        assert response.data["payment"] is None
        assert not Payment.objects.filter(purpose=PaymentPurpose.CONSULTATION).exists()
    else:
        payment = Payment.objects.get(purpose=PaymentPurpose.CONSULTATION)
        assert payment.amount == Decimal("20.00")
        assert payment.consultation_dependent_id is None
        again = api_client.post(TELEMEDICINE_CHARGES, payload, format="json")
        assert again.data["payment"]["id"] == payment.pk


def test_consultation_charge_dependent_and_confirmation(api_client, make_beneficiary, settings):
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    subscription = Subscription.objects.create(beneficiary=beneficiary, covered_until=timezone.now())
    before = subscription.covered_until
    dep = Dependent.objects.create(beneficiary=beneficiary, full_name="Paciente",
                                   birth_date="2010-01-01", relationship=Relationship.CHILD)
    api_client.force_authenticate(beneficiary.user)
    response = api_client.post(TELEMEDICINE_CHARGES, {"patient_kind": "dependent", "patient_id": dep.pk}, format="json")
    assert response.status_code == 200
    payment = Payment.objects.get(pk=response.data["payment"]["id"])
    assert payment.consultation_dependent_id == dep.pk
    assert api_client.post(f"{WEBHOOK}?hmac=segredo", _webhook_body(payment), format="json").status_code == 200
    payment.refresh_from_db()
    subscription.refresh_from_db()
    assert payment.status == PaymentStatus.PAID
    assert subscription.covered_until == before


def test_consultation_charge_rejects_foreign_patient(api_client, make_beneficiary):
    beneficiary = make_beneficiary()
    Subscription.objects.create(beneficiary=beneficiary, covered_until=timezone.now())
    dep = Dependent.objects.create(beneficiary=make_beneficiary(), full_name="Outro paciente",
                                   birth_date="2010-01-01", relationship=Relationship.CHILD)
    api_client.force_authenticate(beneficiary.user)
    assert api_client.post(TELEMEDICINE_CHARGES, {"patient_kind": "dependent", "patient_id": dep.pk}, format="json").status_code == 400
    assert not Payment.objects.filter(purpose=PaymentPurpose.CONSULTATION).exists()


def test_consultation_charge_requires_current_subscription(api_client, make_beneficiary):
    beneficiary = make_beneficiary()
    api_client.force_authenticate(beneficiary.user)
    assert api_client.post(TELEMEDICINE_CHARGES, {"patient_kind": "holder", "patient_id": beneficiary.pk}, format="json").status_code == 400


@pytest.mark.parametrize("role", [Role.WORKER, Role.BISHOP, Role.ADMIN, Role.PROVIDER])
def test_consultation_charge_only_beneficiary(api_client, make_user, role):
    api_client.force_authenticate(make_user(role))
    assert api_client.post(TELEMEDICINE_CHARGES, {}, format="json").status_code == 403


TELEMEDICINE_AUTH = "/api/billing/telemedicine/authorizations/"


@pytest.mark.parametrize("scenario", ["unpaid", "paid", "foreign", "expired", "replay", "no_token", "overdue", "exempt"])
def test_consultation_authorization(api_client, make_beneficiary, settings, scenario):
    settings.DEBUG = True
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    subscription = Subscription.objects.create(beneficiary=beneficiary, covered_until=timezone.now())
    api_client.force_authenticate(beneficiary.user)
    payload = {"patient_kind": "holder", "patient_id": beneficiary.pk}
    if scenario == "no_token":
        assert api_client.post(TELEMEDICINE_ACCESS).status_code == 403
        return
    if scenario == "exempt":
        for i in range(3):
            Dependent.objects.create(beneficiary=beneficiary, full_name=f"Paciente {i}", birth_date="2010-01-01", relationship=Relationship.CHILD)
    else:
        charge = api_client.post(TELEMEDICINE_CHARGES, payload, format="json")
        assert charge.status_code == 200
        payment = Payment.objects.get(pk=charge.data["payment"]["id"])
        payload["payment_id"] = payment.pk
        if scenario != "unpaid":
            assert api_client.post(f"{WEBHOOK}?hmac=segredo", _webhook_body(payment), format="json").status_code == 200
    if scenario == "foreign":
        other = make_beneficiary()
        Subscription.objects.create(beneficiary=other, covered_until=timezone.now())
        api_client.force_authenticate(other.user)
        payload["patient_id"] = other.pk
    response = api_client.post(TELEMEDICINE_AUTH, payload, format="json")
    if scenario in ("unpaid", "foreign"):
        assert response.status_code == 400
        return
    assert response.status_code == 200
    token = response.data["token"]
    if scenario == "expired":
        ConsultationAuthorization.objects.filter(token=token).update(expires_at=timezone.now()-timedelta(seconds=1))
    if scenario == "overdue":
        subscription.covered_until = timezone.now()-timedelta(days=30)
        subscription.save()
    access = api_client.post(TELEMEDICINE_ACCESS, {"token": token}, format="json")
    assert access.status_code == (403 if scenario in ("expired", "overdue") else 200)
    if scenario == "replay":
        assert api_client.post(TELEMEDICINE_ACCESS, {"token": token}, format="json").status_code == 403
        assert api_client.post(TELEMEDICINE_AUTH, payload, format="json").status_code == 400


@pytest.mark.parametrize('scenario', ['pending', 'paid', 'expired_authorization', 'consumed', 'expired_charge', 'different_patient', 'now_exempt', 'overdue'])
def test_consultation_payment_recovery(api_client, make_beneficiary, settings, scenario):
    settings.DEBUG = True
    settings.PIX_WEBHOOK_SECRET = 'segredo'
    beneficiary = make_beneficiary()
    subscription = Subscription.objects.create(beneficiary=beneficiary, covered_until=timezone.now())
    api_client.force_authenticate(beneficiary.user)
    payload = {'patient_kind': 'holder', 'patient_id': beneficiary.pk}
    first = api_client.post(TELEMEDICINE_CHARGES, payload, format='json')
    assert first.status_code == 200
    payment = Payment.objects.get(pk=first.data['payment']['id'])
    if scenario not in ('pending', 'expired_charge'):
        assert api_client.post(f'{WEBHOOK}?hmac=segredo', _webhook_body(payment), format='json').status_code == 200
    if scenario in ('expired_authorization', 'consumed'):
        auth = api_client.post(TELEMEDICINE_AUTH, {**payload, 'payment_id': payment.pk}, format='json')
        assert auth.status_code == 200
        if scenario == 'consumed':
            assert api_client.post(TELEMEDICINE_ACCESS, {'token': auth.data['token']}, format='json').status_code == 200
        else:
            ConsultationAuthorization.objects.filter(payment=payment).update(expires_at=timezone.now()-timedelta(seconds=1))
    if scenario == 'expired_charge':
        Payment.objects.filter(pk=payment.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
    if scenario == 'different_patient':
        dep = Dependent.objects.create(beneficiary=beneficiary, full_name='Outro paciente', birth_date='2010-01-01', relationship=Relationship.CHILD)
        payload = {'patient_kind': 'dependent', 'patient_id': dep.pk}
    if scenario == 'now_exempt':
        for i in range(3):
            Dependent.objects.create(beneficiary=beneficiary, full_name=f'Paciente {i}', birth_date='2010-01-01', relationship=Relationship.CHILD)
    if scenario == 'overdue':
        subscription.covered_until = timezone.now()-timedelta(days=30)
        subscription.save()
    recovered = api_client.post(TELEMEDICINE_CHARGES, payload, format='json')
    if scenario == 'overdue':
        assert recovered.status_code == 400
        return
    assert recovered.status_code == 200
    same = scenario in ('pending', 'paid', 'expired_authorization', 'now_exempt')
    assert (recovered.data['payment']['id'] == payment.pk) is same
    assert Payment.objects.filter(purpose=PaymentPurpose.CONSULTATION).count() == (1 if same else 2)
    if scenario == 'expired_authorization':
        renewed = api_client.post(TELEMEDICINE_AUTH, {**payload, 'payment_id': payment.pk}, format='json')
        assert renewed.status_code == 200
        assert renewed.data['token'] != auth.data['token']
        assert api_client.post(TELEMEDICINE_ACCESS, {'token': renewed.data['token']}, format='json').status_code == 200


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scenario", ["charge", "consume", "confirm"])
def test_consultation_concurrent_requests(make_beneficiary, scenario):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connections
    from billing.services import (BillingError, authorize_consultation,
                                  confirm_payment, consume_consultation_authorization,
                                  create_consultation_charge)

    beneficiary = make_beneficiary()
    Subscription.objects.create(beneficiary=beneficiary, covered_until=timezone.now())
    payload = {"patient_kind": "holder", "patient_id": beneficiary.pk}
    payment = None
    authorization = None
    if scenario != "charge":
        payment = create_consultation_charge(beneficiary, **payload)
    def confirm():
        return confirm_payment(txid=payment.txid, end_to_end_id="E-concurrent-consultation",
                               amount=payment.amount, paid_at=timezone.now())
    if scenario == "consume":
        confirm()
        authorization = authorize_consultation(beneficiary, **payload, payment_id=payment.pk)
    barrier = Barrier(2)
    def run():
        try:
            barrier.wait(timeout=10)
            if scenario == "charge":
                return create_consultation_charge(beneficiary, **payload).pk
            if scenario == "confirm":
                return confirm().pk
            try:
                return consume_consultation_authorization(beneficiary, authorization.token).pk
            except BillingError:
                return None
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        results = [future.result(timeout=30) for future in futures]
    if scenario == "consume":
        assert results.count(authorization.pk) == 1
        assert results.count(None) == 1
    else:
        assert results[0] == results[1]
    assert Payment.objects.filter(beneficiary=beneficiary, purpose=PaymentPurpose.CONSULTATION).count() == 1
    if scenario == "confirm":
        payment.refresh_from_db()
        assert payment.status == PaymentStatus.PAID


@pytest.mark.parametrize("scenario", ["amount", "other_patient", "foreign_token"])
def test_consultation_security_boundaries(api_client, make_beneficiary, settings, scenario):
    settings.DEBUG = True
    settings.PIX_WEBHOOK_SECRET = "segredo"
    beneficiary = make_beneficiary()
    Subscription.objects.create(beneficiary=beneficiary, covered_until=timezone.now())
    api_client.force_authenticate(beneficiary.user)
    payload = {"patient_kind": "holder", "patient_id": beneficiary.pk}
    charge = api_client.post(TELEMEDICINE_CHARGES, {**payload, "amount": "0.01"}, format="json")
    assert charge.status_code == 200
    payment = Payment.objects.get(pk=charge.data["payment"]["id"])
    assert payment.amount == Decimal("20.00")
    if scenario == "amount":
        return
    assert api_client.post(f"{WEBHOOK}?hmac=segredo", _webhook_body(payment), format="json").status_code == 200
    if scenario == "other_patient":
        dependent = Dependent.objects.create(beneficiary=beneficiary, full_name="Outro paciente", birth_date="2010-01-01", relationship=Relationship.CHILD)
        assert api_client.post(TELEMEDICINE_AUTH, {"patient_kind": "dependent", "patient_id": dependent.pk, "payment_id": payment.pk}, format="json").status_code == 400
    else:
        auth = api_client.post(TELEMEDICINE_AUTH, {**payload, "payment_id": payment.pk}, format="json")
        assert auth.status_code == 200
        other = make_beneficiary()
        Subscription.objects.create(beneficiary=other, covered_until=timezone.now())
        api_client.force_authenticate(other.user)
        assert api_client.post(TELEMEDICINE_ACCESS, {"token": auth.data["token"]}, format="json").status_code == 403
        assert ConsultationAuthorization.objects.get(token=auth.data["token"]).consumed_at is None
