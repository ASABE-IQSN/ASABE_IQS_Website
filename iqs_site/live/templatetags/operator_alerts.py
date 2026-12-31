from django import template

register = template.Library()


@register.inclusion_tag("_operator_alerts.html", takes_context=True)
def operator_alerts(context, show="desk"):
    """What has stopped, on a page for staff. Put it where the alerts should appear.

    show: "desk", "phone" for only what the performance events need, or "all" to
    add what isn't urgent.
    """
    from live.views import _asset_version

    return {"show": show, "request": context["request"],
            "v": _asset_version("live/js/alerts.js", "live/css/alerts.css")}
