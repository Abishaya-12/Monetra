import re


def csrf_post(client, path, **kwargs):
    """Submit a POST with the CSRF token established by a rendered page."""
    base_url = kwargs.pop("base_url", "https://localhost")
    page = client.get("/", follow_redirects=True, base_url=base_url)
    match = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)
    if match is None:
        raise AssertionError("A rendered page did not establish a CSRF token")
    token = match.group(1).decode("ascii")

    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault("X-CSRF-Token", token)
    return client.post(path, headers=headers, base_url=base_url, **kwargs)
