"""
The pages and the API that read or write subscribers' data: the member page, the admin page, the JSON API.

Each route is behind a member's sign-in, the admin password or Twilio's signature, or says why it is not.
``public/`` never imports this folder (pyproject.toml checks it).
"""
