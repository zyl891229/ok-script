from ok.core.icons import Icon


def resolve_icon(icon, fallback=...):
    from qfluentwidgets import FluentIcon

    try:
        return FluentIcon[Icon(icon).name]
    except (KeyError, TypeError, ValueError):
        return icon or (FluentIcon.INFO if fallback is ... else fallback)
