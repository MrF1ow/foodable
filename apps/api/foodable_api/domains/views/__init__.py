"""The ``views`` domain: composite reads for the web's pages (I8).

A page whose loader would fan out to more than three resources reads one view instead.
Each view embeds the viewer (``GET /api/v1/me``'s answer, I5), so the web resolves the
person and the page with one call and the api runs ``viewer()`` once for both. It
has no tables, tools or jobs of its own: it answers from the other domains' routes.
``main.create_app`` includes its router after the domains'.
"""
