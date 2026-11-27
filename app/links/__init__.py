"""Reading web links that customers send: the rules (`guard`), the reputation check (`reputation`), the
page-to-text conversion (`extract`) and the fetcher that runs in its own process (`fetcher`).

Nothing in this package imports the service's configuration: the fetcher process is started with an empty
environment and must never load `.env` or any secret.
"""
