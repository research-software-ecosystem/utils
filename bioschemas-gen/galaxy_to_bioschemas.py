import glob
import json
import os
import time
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests
import validators
from rdflib import Graph
from tabulate import tabulate

# Graph.parse(<url>) does a single plain urlopen, so the HTTP 503
# ("Backend.max_conn reached") GitHub returned for EDAM_dev.owl on
# 27 December 2026 failed the whole bioschemas job.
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

        q = edam_kg.query(query)
        for r in q:
            # uri = r['entity']
            uri = r["entity"].rsplit("/", 1)[-1]
            res.append(f"{uri}")

    return res


def getBiotoolsIdFromGalaxy(tool_data) -> str:
    """
    Get the bio.tools ID from the galaxy data.
    """
    if tool_data.get("bio.tool_ID"):
        biotools_id = "biotools:" + tool_data["bio.tool_ID"]
        # biotools_id = tool_data["bio.tool_ID"]
        return biotools_id
    return None


def getGalaxyServers(tool_data) -> list:
    """
    Get Galaxy servers list where given tool is available.
    """

    res = []
    keystart = "Number_of_tools_on_"

    for k in tool_data:
        if k.startswith(keystart) and tool_data[k] > 0:
            server = k.split(keystart)[-1]
            if server in server_dict:
                if server not in res:
                    res.append(server_dict[server])
            else:
                print(f"WARNING: Galaxy instance {server} not found in servers list.")

    return res


def rdfize(data) -> Graph:
    prefix = """
    @prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
    @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
    @prefix schema: <http://schema.org/> .
    @prefix biotools: <https://bio.tools/> .
    @prefix bioschemas: <http://bioschemas.org/> .
    @prefix bioconda: <https://github.com/bioconda/bioconda-recipes/tree/master/recipes/> .
    @prefix galaxytool: <https://github.com/galaxyproject/tools-iuc/tree/master/tools/> .
    @prefix workflowhub: <https://workflowhub.eu/workflows/> .
    @prefix edam: <http://edamontology.org/> .
    @prefix biii: <https://biii.eu/> .
    """

    triples = ""

    ## Minimum
    description = None
    name = None
    url = None

    ## Recommended
    edam_topics = []  # applicationSubCategory
    edam_operations = []  # featureList
    version = None

    ## Optional
    code_repository = None
    date_created = None
    output_format = []  # encodingFormat, biochemas:output
    tool_ids = []  # hasPart
    biotools_id = None  # identifier
    biii_id = None  # identifier
    bioconda_id = None  # identifier
    galaxywf_ids = []  # isPartOf
    keywords = []

    ## Minimum
    if "Description" in data:
        description = data["Description"]
    if "Suite_ID" in data:
        name = data["Suite_ID"]
    if "Suite_source" in data:
        url = data["Suite_source"]

    ## Recommended
    if "EDAM_topics" in data:
        top = getEdamUrisFromLabels(
            data["EDAM_topics"]
        )  ## Only labels are available atm, should be URis, see https://github.com/galaxyproject/galaxy_codex/issues/709
        for t in top:
            edam_topics.append("edam:" + t)
    if (
        "EDAM_operations" in data
    ):  ## Only labels are available atm, should be URis, see https://github.com/galaxyproject/galaxy_codex/issues/709
        ope = getEdamUrisFromLabels(data["EDAM_operations"])
        for o in ope:
            edam_operations.append("edam:" + o)
    if "Suite_version" in data:
        version = data["Suite_version"]

    ## Optional
    if "Homepage" in data:
        code_repository = data["Homepage"]
    if "Suite_first_commit_date" in data:
        date_created = data["Suite_first_commit_date"]
    if "Tool_output_formats" in data:
        output_format.extend(data["Tool_output_formats"])
    if "Tool_IDs" in data:
        tool_ids.extend(data["Tool_IDs"])
    if data.get("bio.tool_ID"):
        biotools_id = "biotools:" + data["bio.tool_ID"]
    if data.get("biii_ID"):
        biii_id = "biii:" + data["biii_ID"]
    if (
        "Suite_conda_package" in data
        and data["Suite_conda_package"]
        and data["Suite_conda_package"] != "@EXECUTABLE@"
    ):
        # Written as a full IRI because package names may contain characters
        # (e.g. "+" in blast+) that are invalid in a Turtle prefixed name.
        bioconda_id = (
            "<https://github.com/bioconda/bioconda-recipes/tree/master/recipes/"
            + quote(data["Suite_conda_package"].strip(), safe="")
            + ">"
        )  # exceptions: pharokka, rnashapes

    if "Related_Workflows" in data:
        for workflow in data["Related_Workflows"]:
            for wf in workflow:
                if wf == "link":
                    galaxywf_ids.append(workflow[wf])

    if "ToolShed_categories" in data:
        keywords.extend(data["ToolShed_categories"])

    try:
        if name:
            ## Mandatory
            package_uri = f"galaxytool:{name}"
            triples += f"{package_uri} rdf:type schema:SoftwareApplication .\n"

            ## Minimum

            # dc:conformsTo
            triples += f"{package_uri} schema:conformsTo <https://bioschemas.org/profiles/ComputationalTool/1.0-RELEASE> .\n"

            # description
            if description:
                triples += f'''{package_uri} schema:description """{description}""" .\n'''  # see package infernal for ex. of special characters issue

            # name
            triples += f'{package_uri} schema:name "{name}" .\n'

            # url
            if url and validators.url(url):
                triples += f"{package_uri} schema:url <{url}> .\n"

            ## Recommended

            # applicationCategory

            # applicationSubCategory
            for top in edam_topics:
                triples += f"{package_uri} schema:applicationSubCategory {top} .\n"

            # author

            # citation

            # featureList
            for ope in edam_operations:
                triples += f"{package_uri} schema:featureList {ope} .\n"

            # license

            # softwareVersion
            if version:
                triples += f'{package_uri} schema:softwareVersion "{version}" .\n'

            ## Optional

            # applicationSuite

            # codeRepository
            if code_repository:
                triples += (
                    f"{package_uri} schema:codeRepository <{code_repository}> .\n"
                )

            # contributor
            # discussionUrl
            # downloadUrl
            # funder

            # hasPart
            # for tid in tool_ids:
            #   triples += f"{package_uri} schema:hasPart galaxytool:{tid} .\n"

            # identifier
            if biotools_id:
                triples += f"{package_uri} schema:identifier {biotools_id} .\n"
            if bioconda_id:
                triples += f"{package_uri} schema:identifier {bioconda_id} .\n"
            if biii_id:
                triples += f"{package_uri} schema:identifier {biii_id} .\n"

            # input
            # isAccessibleForFree
            # isBasedOn

            # isPartOf
            for galaxywf_id in galaxywf_ids:
                triples += f"{package_uri} schema:isPartOf <{galaxywf_id}> .\n"
                # if galaxywf_id.startswith("https://workflowhub.eu/"):
                # triples += f'<https://workflowhub.eu/> rdf:type schema:Website .\n'

            for galaxy_server in getGalaxyServers(data):
                triples += f"{package_uri} schema:isPartOf <{galaxy_server}> .\n"
                triples += f"<{galaxy_server}> rdf:type schema:WebSite .\n"

            # keywords
            # for server in server_dict.values():
            for key in keywords:
                triples += f'{package_uri} schema:keywords "{key}" .\n'

            # operatingSystem

            # output
            for of in output_format:
                triples += f'{package_uri} schema:encodingFormat "{of}" .\n'
                triples += f'{package_uri} bioschemas:output "{of}" .\n'

            # programmingLanguage

            # provider
            triples += f"{package_uri} schema:provider <https://galaxyproject.org/> .\n"
            triples += '<https://galaxyproject.org/> schema:type "Organization" .\n'

            # softwareAddOn
            # softwareHelp
            # thumbnailUrl

            ## Other

            if date_created:
                triples += f'{package_uri} schema:dateCreated "{date_created}" .\n'

            g = Graph()
            g.parse(data=prefix + "\n" + triples, format="turtle")
            print(g.serialize(format="turtle"))
            return g

    except Exception:
        print("PARSING ERROR for:")
        print(prefix + "\n" + triples)
        raise


def get_galaxy_files_in_repo():
    tools = []
    # for data_file in glob.glob("../../content/data/*/*.galaxy.json"):
    for data_file in glob.glob("../../content/imports/galaxy/*.galaxy.json"):
        if "geometric means (dead wood)" in data_file:
            continue
        if "tophat_fusion_post" in data_file:
            continue
        if "wound healing scratch assay image analysis" in data_file:
            continue
        if "make data paper sketches from eml" in data_file:
            continue
        if "scripting tools" in data_file:
            continue
        else:
            tools.append(data_file)
    return tools


def process_tools_by_id(rdf_graph, id="SPROUT"):
    """
    Go through all galaxy entries and produce an RDF graph representation (BioSchemas / TTL).
    """
    tool_files = get_galaxy_files_in_repo()

    for tool_file in tool_files:
        tool_name = os.path.basename(tool_file)
        tool_name = tool_name.removesuffix(".galaxy.json")

        if id == tool_name:
            path = Path(tool_file)
            tool = json.loads(path.read_text(encoding="utf-8"))

            tool_id = None
            if "Suite_ID" in tool:
                tool_id = tool["Suite_ID"]

            if tool_id is None:
                print(f"WARNING: no tool id found for {tool_file}!")
                continue

            # tpe_id = tool_id.lower()
            # directory = os.path.join("..", "..", "content", "data", tpe_id)

            ## generate graph for specified tool
            temp_graph = rdfize(tool)

            if temp_graph:
                rdf_graph += temp_graph
            else:
                tool_warnings.append(tool_id)

    return rdf_graph


def clean():
    for data_file in glob.glob(r"../../content/data/*/*.galaxy.jsonld"):
        print(f"removing file {data_file}")
        os.remove(data_file)
    for data_file in glob.glob(r"../../content/data/*/*.galaxy.ttl"):
        print(f"removing file {data_file}")
        os.remove(data_file)


def process_tools(rdf_graph):
    """
    Go through all galaxy entries and produce an RDF graph representation (BioSchemas / TTL).
    """
    tool_files = get_galaxy_files_in_repo()

    for tool_file in tool_files:
        print(f"processing {tool_file}")
        tool_name = os.path.basename(tool_file)
        tool_name = tool_name.removeprefix("bioconda_").removesuffix(".yaml")

        path = Path(tool_file)
        tool = json.loads(path.read_text(encoding="utf-8"))

        tool_id = None
        if "package" in tool:
            tool_id = tool["package"]

        # if tool_id is None:
        #     print(f"WARNING: no bioconda id found in {tool_file}, using file basename instead.")
        #     tool_id = tool_name

        # biotools_id = getBiotoolsIdFromGalaxy(tool)
        # if biotools_id:
        #     tpe_id = biotools_id.lower().split("biotools:", 1)[-1]
        # else:
        #     print(f"WARNING: no biotools id found for {tool_file}, using galaxy id to create data directory instead.")
        #     tpe_id = tool_id

        # directory = os.path.join("..", "..", "content", "data", tpe_id)

        # if not os.path.exists(directory):
        #     print(f"WARNING: Directory {directory} does not exist for {tool_id}!")
        #     continue

        ## generate debian TTL file

        temp_graph = rdfize(tool)

        if temp_graph:
            rdf_graph += temp_graph
        else:
            tool_warnings.append(tool_id)

    return rdf_graph


def generate_dump(directory):
    """
    Produce an single RDF file for all imported tools.
    """
    rdf_graph = Graph()

    # process_tools_by_id(rdf_graph, "bowtie2")
    process_tools(rdf_graph)
    rdf_graph.serialize(
        format="turtle", destination=os.path.join(directory, "galaxy-dump.ttl")
    )

    show_stats(rdf_graph)


def show_stats(rdf_graph):
    """
    Display Bioschemas classes and properties counts.
    """

    ### display used classes
    classes_counts = """
    SELECT ?c (count(?c) as ?count) WHERE {
        ?s rdf:type ?c .
    }
    GROUP BY ?c
    ORDER BY DESC(?count)
    """

    res = rdf_graph.query(classes_counts)
    print()
    print("Used classes")
    print(tabulate(res))

    ### display used properties
    property_counts = """
    SELECT ?p (count(?p) as ?count) WHERE {
        ?s ?p ?o .
    }
    GROUP BY ?p
    ORDER BY DESC(?count)
    """

    res = rdf_graph.query(property_counts)
    print()
    print("Used properties")
    print(tabulate(res))


if __name__ == "__main__":
    edam_version = "https://github.com/edamontology/edamontology/raw/main/EDAM_dev.owl"
    edam_kg = Graph()
    edam_kg.parse(data=get_with_retries(edam_version, "EDAM ontology"), format="xml")

    server_table = "https://raw.githubusercontent.com/galaxyproject/galaxy_codex/refs/heads/main/sources/data/available_public_servers.csv"
    df = pd.read_table(server_table)

    server_dict = pd.Series(df.url.values, index=df.name).to_dict()
    server_dict = {k.replace(" ", "_"): v for k, v in server_dict.items()}

    tool_warnings = []
    directory = "../../content/datasets"

    generate_dump(directory)

    for tool_id in tool_warnings:
        print(f"WARNING: No graph generated for tool {tool_id}: formatting error.")

    print(
        f"{len(tool_warnings)} tools could not be processed due to formatting errors."
    )

    # clean()
    # process_tools()
    # process_tools_by_id("jbrowse_2")
