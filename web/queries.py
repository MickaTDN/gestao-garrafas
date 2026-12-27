from accounts.permissions import visible_movements
from inventory.models import Movement


def confirmed_movements(actor):
    return visible_movements(actor, Movement.objects.filter(status=Movement.Status.CONFIRMED))
