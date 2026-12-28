"""
Everything that reads or writes subscribers' data: the member and admin pages and the JSON API.

Each route is behind a member's sign-in, the admin password or Twilio's signature, or says why it is not.
``public/`` never imports this folder (pyproject.toml checks it).
"""
