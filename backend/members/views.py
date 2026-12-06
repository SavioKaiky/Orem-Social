import re

from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.shortcuts import get_object_or_404
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import CreateAPIView, RetrieveAPIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from accounts.models import Role
from accounts.validators import only_digits
from billing.models import Payment, PaymentPurpose, PaymentStatus

from .models import BeneficiaryProfile, BeneficiaryStatus, Dependent, TermsVersion
from .permissions import CanViewReports, MemberDataAccess
from .serializers import (
    BeneficiaryRegistrationSerializer,
    BeneficiarySerializer,
    DependentSerializer,
    TermsSerializer,
)


def scope_queryset(queryset, user, *, worker_lookup, owner_lookup):
    """
    Define o que cada papel enxerga:
    Admin e Bispo veem tudo; Obreiro só o que é dos seus beneficiários;
    Beneficiário só o que é dele; os demais não veem nada.
    """
    if user.role in (Role.ADMIN, Role.BISHOP):
        return queryset
    if user.role == Role.WORKER:
        return queryset.filter(**{worker_lookup: user})
    if user.role == Role.BENEFICIARY:
        return queryset.filter(**{owner_lookup: user})
    return queryset.none()


class CurrentTermsView(RetrieveAPIView):
    """Termos de Uso vigentes (público, para exibir antes do cadastro)."""

    serializer_class = TermsSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    def get_object(self):
        return get_object_or_404(TermsVersion, is_current=True)


class BeneficiaryRegistrationView(CreateAPIView):
    """Autocadastro do beneficiário (público, com limite de tentativas por IP)."""

    serializer_class = BeneficiaryRegistrationSerializer
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "register"

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = serializer.save()
        output = BeneficiarySerializer(profile, context=self.get_serializer_context())
        return Response(output.data, status=status.HTTP_201_CREATED)


class BeneficiaryViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):
    serializer_class = BeneficiarySerializer
    permission_classes = [MemberDataAccess]
    http_method_names = ["get", "patch", "head", "options"]

    def scoped_queryset(self):
        """Recorte por papel + filtros (?state=GO&status=active&search=...), sem joins extras."""
        queryset = BeneficiaryProfile.objects.all()
        if getattr(self, "swagger_fake_view", False):
            return queryset.none()
        queryset = scope_queryset(
            queryset, self.request.user, worker_lookup="worker__user", owner_lookup="user"
        )
        params = self.request.query_params
        if params.get("state"):
            queryset = queryset.filter(state=params["state"].upper())
        if params.get("status"):
            queryset = queryset.filter(status=params["status"])
        search = params.get("search")
        if search:
            condition = Q(user__full_name__icontains=search)
            digits = only_digits(search)
            if digits:
                condition |= Q(user__cpf__startswith=digits)
            queryset = queryset.filter(condition)
        month = self.request.query_params.get("month")
        if self.action in ("list", "summary") and month is not None:
            if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month) or not 1 <= int(month[:4]) <= 9998:
                raise ValidationError({"month": "Informe o mês no formato AAAA-MM."})
            year, month_number = map(int, month.split("-"))
            queryset = queryset.filter(created_at__year=year, created_at__month=month_number)

        return queryset

    def get_queryset(self):
        queryset = self.scoped_queryset()
        return (
            queryset
            .select_related("user", "worker__user")
            .prefetch_related(
                Prefetch(
                    "dependents",
                    queryset=Dependent.objects.filter(is_active=True),
                    to_attr="active_dependents",
                )
            )
            .order_by("user__full_name", "pk")
        )

    @action(detail=False, methods=["get"], permission_classes=[CanViewReports])
    def summary(self, request):
        """Totais por grupo regional (estado) e situação, respeitando o recorte do usuário."""
        queryset = self.scoped_queryset()
        rows = (
            queryset
            .order_by("state")
            .values("state", "status")
            .annotate(total=Count("id"))
        )
        groups = {}
        for row in rows:
            group = groups.setdefault(
                row["state"],
                {"group": f"OREM/{row['state']}", "state": row["state"], "total": 0, "by_status": {}},
            )
            group["total"] += row["total"]
            group["by_status"][row["status"]] = row["total"]
        data = list(groups.values())
        result = {"total": sum(g["total"] for g in data), "groups": data}
        if request.user.role == Role.WORKER:
            confirmed_contributions = Payment.objects.filter(
                beneficiary_id=OuterRef("pk"),
                purpose=PaymentPurpose.CONTRIBUTION,
                status=PaymentStatus.PAID,
            )
            retention = queryset.filter(Exists(confirmed_contributions)).aggregate(
                contributors=Count("pk"),
                active_contributors=Count("pk", filter=Q(status=BeneficiaryStatus.ACTIVE)),
            )
            contributors = retention["contributors"]
            retention["percentage"] = (
                round(100 * retention["active_contributors"] / contributors, 2)
                if contributors
                else None
            )
            result["retention"] = retention
        if request.user.role in (Role.BISHOP, Role.WORKER):
            active_holders = sum(group["by_status"].get(BeneficiaryStatus.ACTIVE, 0) for group in data)
            eligible_holders = queryset.filter(status=BeneficiaryStatus.ACTIVE)
            active_dependents = Dependent.objects.filter(beneficiary__in=eligible_holders, is_active=True).count()
            result["prebenda"] = {
                "active_holders": active_holders,
                "active_dependents": active_dependents,
                "total_reais": active_holders * 2 + active_dependents,
            }
        return Response(result)


class DependentViewSet(viewsets.ModelViewSet):
    """Dependentes. DELETE desativa o dependente (não apaga o histórico)."""

    serializer_class = DependentSerializer
    permission_classes = [MemberDataAccess]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        queryset = Dependent.objects.filter(is_active=True).select_related("beneficiary__user")
        if getattr(self, "swagger_fake_view", False):
            return queryset.none()
        return scope_queryset(
            queryset,
            self.request.user,
            worker_lookup="beneficiary__worker__user",
            owner_lookup="beneficiary__user",
        )

    def perform_destroy(self, instance):
        instance.is_active = False
        instance.save(update_fields=["is_active", "updated_at"])