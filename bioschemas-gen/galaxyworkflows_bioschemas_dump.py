# from pathlib import Path

# from matplotlib.pylab import rint
# import yaml
import json
import time

# from rdflib import ConjunctiveGraph
import requests
from rdflib import Graph

# Graph.parse(<url>) does a single plain urlopen, so an HTTP 503 from GitHub
# for EDAM_dev.owl (as on 27 December 2026) fails the whole dump.
TIMEOUT = (10, 120)  # (connect, read)
RETRY_ATTEMPTS = 5
RETRY_BACKOFF = 4  # seconds, doubling: 4, 8, 16, 32
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


def get_with_retries(url, description):
    """GET a URL and return the response body, retrying transient failures
    with exponential backoff. A 4xx answer is not retried.
    """
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            response = requests.get(url, timeout=TIMEOUT)
            if response.status_code not in RETRY_STATUSES:
                response.raise_for_status()
                return response.content
            reason = f"HTTP {response.status_code}"
        except requests.HTTPError as exc:
            raise SystemExit(f"failed to retrieve {description}: {exc}") from exc
        except requests.RequestException as exc:
            reason = str(exc) or type(exc).__name__

        if attempt == RETRY_ATTEMPTS:
            break
        delay = RETRY_BACKOFF * 2 ** (attempt - 1)
        print(f"{description} failed ({reason}); retrying in {delay}s")
        time.sleep(delay)

    raise SystemExit(
        f"failed to retrieve {description} after {RETRY_ATTEMPTS} attempts: {reason}"
    )


edam_version = "https://github.com/edamontology/edamontology/raw/main/EDAM_dev.owl"

kg = Graph()
kg.parse(data=get_with_retries(edam_version, "EDAM ontology"), format="xml")


def getEdamUrisFromLabels(edam_labels) -> list:
    """
    Get EDAM URIs from EDAM labels.
    """

    res = []

    for lab in edam_labels:
        query = f"""
    PREFIX edam: <http://edamontology.org/>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>

    SELECT ?label ?entity WHERE {{
        ?entity rdfs:label '{lab}' .
    }}
    """

        q = kg.query(query)
        for r in q:
            uri = r["entity"].rsplit("/", 1)[-1]
            res.append(f"{uri}")

    return res


def get_metadata(url):

    data = json.loads(get_with_retries(url, "galaxy workflows metadata"))
    return data


def rdfize(data) -> Graph:

    prefix = """
    @prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
    @prefix schema: <http://schema.org/> .
    @prefix biotools: <https://bio.tools/> .
    @prefix edam: <http://edamontology.org/> .
    """

    triples = ""

    try:
        for entry in data:
            ## Minimum
            if "link" in entry:
                package_uri = f"<{entry['link']}>"
                triples += f"{package_uri} rdf:type schema:ComputationalWorkflow .\n"
                triples += f'{package_uri} schema:url "{entry["link"]}" .\n'

                if "name" in entry:
                    triples += (
                        f"{package_uri} schema:name "
                        + json.dumps(entry["name"])
                        + " .\n"
                    )

                if "description" in entry:
                    triples += (
                        f"{package_uri} schema:description "
                        + json.dumps(entry["description"])
                        + " .\n"
                    )

                ## Recommended
                # if "id" in entry.keys():
                #     triples += f'{package_uri} schema:identifier "{entry["id"]}" .\n'

                if "doi" in entry:
                    # if validators.url({entry["doi"]}):
                    triples += f'{package_uri} schema:citation "{entry["doi"]}" .\n'

                if "latest_version" in entry:
                    triples += f'{package_uri} schema:softwareVersion "{entry["latest_version"]}" .\n'

                if "license" in entry:
                    triples += f'{package_uri} schema:license "{entry["license"]}" .\n'

                if "creators" in entry:
                    for creator in entry["creators"]:
                        triples += f'{package_uri} schema:author "{creator}" .\n'

                if "edam_operation" in entry:
                    ope = getEdamUrisFromLabels(entry["edam_operation"])
                    for o in ope:
                        triples += f"{package_uri} schema:featureList edam:{o} .\n"

                if "edam_topic" in entry:
                    top = getEdamUrisFromLabels(entry["edam_topic"])
                    for t in top:
                        triples += (
                            f"{package_uri} schema:applicationSubCategory edam:{t} .\n"
                        )

                ## Optional
                if "create_time" in entry:
                    triples += (
                        f'{package_uri} schema:dateCreated "{entry["create_time"]}" .\n'
                    )

                if "update_time" in entry:
                    triples += f'{package_uri} schema:dateModified "{entry["update_time"]}" .\n'

                if "source" in entry:
                    if entry["source"] == "WorkflowHub":
                        server = "https://workflowhub.eu"
                        triples += f"{package_uri} schema:isPartOf <{server}> .\n"
                        triples += f"<{server}> rdf:type schema:WebSite .\n"
                    elif entry["source"].startswith("https://"):
                        server = entry["source"]
                        triples += f"{package_uri} schema:isPartOf <{server}> .\n"
                        triples += f"<{server}> rdf:type schema:WebSite .\n"

                if "tags" in entry:
                    for tag in entry["tags"]:
                        triples += f'{package_uri} schema:keywords "{tag}" .\n'

        g = Graph()
        g.parse(data=prefix + "\n" + triples, format="turtle")
        print(g.serialize(format="turtle"))
        g.serialize(
            format="turtle",
            destination="../../content/datasets/galaxyworkflow-dump.ttl",
        )

    except Exception:
        print("PARSING ERROR for:")
        print(prefix + "\n" + triples)
        raise


if __name__ == "__main__":
    url = "https://raw.githubusercontent.com/galaxyproject/galaxy_codex/refs/heads/main/communities/all/resources/workflows.json"
    data = get_metadata(url)
    rdfize(data)
    # rdfize(data[1:100])
