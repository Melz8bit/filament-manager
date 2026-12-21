from .constants import APP_VERSION


def theme(request):
    return {"dark_mode": request.session.get("theme") == "dark", "app_version": APP_VERSION}
