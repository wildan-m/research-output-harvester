"""Research Output Harvester.

Builds and refreshes one deduplicated publication register for a university research
office from three sources: the OpenAlex works snapshot, the Crossref public data file
(topped up through the Crossref REST API between releases) and the institution's own
repository over OAI-PMH.
"""

__version__ = "1.0.0"
