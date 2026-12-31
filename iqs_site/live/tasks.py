from celery import shared_task


@shared_task
def check_durability_clock():
    """Runs when the durability clock should reach zero. Does nothing if it hasn't."""
    from .run_state import check_clock  # run_state imports this file

    check_clock()
