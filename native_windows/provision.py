"""One-time provisioning, only in the empty native database, credentials via stdin."""

import json
import os
import sys

from .package import UnsafeOperation


def account(request):
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError

    from accounts.models import User

    username, password = request.get("username"), request.get("password")
    if not isinstance(username, str) or not username.strip() or not isinstance(password, str):
        raise UnsafeOperation("Preencha o nome da conta inicial e a palavra-passe.")
    user = User(username=username, role="admin")
    try:
        user._meta.get_field("username").clean(username, user)
    except ValidationError as error:
        raise UnsafeOperation(
            "Nome da conta inicial inválido. Confirme os caracteres e o comprimento."
        ) from error
    try:
        validate_password(password, user)
    except ValidationError as error:
        # Report Django's results for the configured built-ins only. Unknown
        # validators must not echo caller input through an exception or log.
        known = {
            "password_too_short",
            "password_too_common",
            "password_entirely_numeric",
            "password_too_similar",
        }
        messages = [
            str(item.message) % item.params if item.params else str(item.message)
            for item in error.error_list
            if item.code in known
        ]
        raise UnsafeOperation(
            "Palavra-passe recusada. " + (" ".join(messages) or "Escolha outra palavra-passe.")
        ) from error
    return user


def main():
    import django

    django.setup()
    from django.db import DatabaseError, IntegrityError, OperationalError

    request = json.load(sys.stdin)
    user = account(request)
    if sys.argv[1:] == ["--validate"]:
        return
    if os.environ.get("GVA_MAINTENANCE") != "1" or sys.argv[1:]:
        raise UnsafeOperation("Apenas a inicialização administrativa pode criar a conta inicial.")
    try:
        populate(user, request)
    except IntegrityError as error:
        raise UnsafeOperation(
            "Conflito de integridade ao criar a conta ou os dados iniciais. Preserve a base e o diário."
        ) from error
    except OperationalError as error:
        raise UnsafeOperation(
            "O PostgreSQL recusou ou perdeu a ligação durante a criação da conta. Preserve a base e o diário."
        ) from error
    except DatabaseError as error:
        raise UnsafeOperation(
            "A base não concluiu a criação da conta inicial. Preserve a base e o diário."
        ) from error


def populate(user, request):
    from django.db import transaction
    from django.utils import timezone

    from accounts.models import User
    from inventory.models import AuditEvent, ImportBatch, Location, OpeningBalance, Reference

    with transaction.atomic():
        if User.objects.exists() or Reference.objects.exists() or ImportBatch.objects.exists():
            raise UnsafeOperation(
                "A conta inicial ou os dados já existem. Preserve a instalação e contacte a informática."
            )
        user.set_password(request["password"])
        user.save()
        if request["synthetic"]:
            location = Location.objects.order_by("pk").first()
            for code, name, capacity, stock in [
                ("SYN-C-1", "Exemplo fictício Azul", 6, 24),
                ("SYN-C-2", "Exemplo fictício Verde", 12, 0),
                ("SYN-C-3", "Exemplo fictício sem capacidade", None, 9),
            ]:
                ref = Reference.objects.create(
                    code=code,
                    name=name,
                    box_capacity=capacity,
                    current_stock=stock,
                    location=location,
                )
                OpeningBalance.objects.create(
                    reference=ref,
                    quantity=stock,
                    date=timezone.localdate(),
                    explanation="Validação sintética da instalação nativa. Não provém do Excel.",
                )
        AuditEvent.objects.create(
            actor=user, action="native.initialized", details={"synthetic": request["synthetic"]}
        )


if __name__ == "__main__":
    try:
        main()
    except UnsafeOperation as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)
    except Exception:
        # Tracebacks and the underlying database errors can contain private values.
        sys.exit(1)
