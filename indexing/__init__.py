"""The offline indexing path: building the corpus ahead of any request.

Code here runs from scripts, never from a request. It may use the layers the
API shares with it, app.core and app.repositories; nothing under app/
imports from this package. Database access stays in app.repositories even
when only this package calls it, so the SQL lives in one place.

arxiv_client.py reads arXiv's Atom API. acquisition_policy.py decides, without
I/O, which articles and units to fetch, what a response means and when to try
again; acquisition_fetcher.py carries those decisions out against
export.arxiv.org and the database.
"""
