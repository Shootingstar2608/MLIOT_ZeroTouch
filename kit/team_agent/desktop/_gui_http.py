"""Official task screen endpoints and in-container credential handling."""

SCREENSHOT_URL = "http://gui.local:8000/v1/screenshot"
ACTION_URL = "http://gui.local:8000/v1/action"


def auth_setup(url: str, token_env: str) -> str:
    source = f"token = os.environ.get({token_env!r}, '')\n"
    if url not in {SCREENSHOT_URL, ACTION_URL}:
        return source + "open_gui_request = urllib.request.urlopen\n"

    # The task-file credential belongs to this endpoint and must stay there.
    return source + (
        "from pathlib import Path\n"
        "if not token:\n"
        "    try:\n"
        "        token = Path('/app/.gui_token').read_text(encoding='utf-8').strip()\n"
        "    except FileNotFoundError:\n"
        "        pass\n"
        "class NoRedirect(urllib.request.HTTPRedirectHandler):\n"
        "    def redirect_request(self, req, fp, code, msg, headers, newurl):\n"
        "        return None\n"
        "open_gui_request = urllib.request.build_opener(NoRedirect()).open\n"
    )
