from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
import respx

from app.integrations.graph import GraphClient, GraphError, GraphMailTransport, SharePointUploader
from app.integrations.mail import Attachment, MailError, MailMessage

GRAPH = "https://graph.microsoft.com/v1.0"
SITE = "contoso.sharepoint.com,1111,2222"
DRIVE = "b!drive"
DRIVE_URL = f"{GRAPH}/sites/{SITE}/drives/b%21drive"


class StaticToken:
    async def token(self) -> str:
        return "graph-token"


@pytest.fixture
async def graph() -> Any:
    async with httpx.AsyncClient(base_url=GRAPH) as http:
        yield GraphClient(http, StaticToken())


@respx.mock
async def test_upload_creates_folders_then_replaces_the_file(graph: GraphClient) -> None:
    base = respx.post(f"{DRIVE_URL}/root/children").respond(
        409, json={"error": {"code": "nameAlreadyExists"}}
    )
    person = respx.post(f"{DRIVE_URL}/root:/Geraeteuebergabe:/children").respond(
        201, json={"id": "f"}
    )
    put = respx.put(
        f"{DRIVE_URL}/root:/Geraeteuebergabe/Muster_Max/2026-12-18_Tausch_Muster_Max_UEB-2026-0042.pdf:/content"
    ).respond(201, json={"id": "1", "webUrl": "https://contoso.sharepoint.com/x.pdf"})
    uploader = SharePointUploader(graph, SITE, DRIVE, "/Geraeteuebergabe/")

    url = await uploader.upload(
        "Muster_Max", "2026-12-18_Tausch_Muster_Max_UEB-2026-0042.pdf", b"%PDF-1.7"
    )

    assert url == "https://contoso.sharepoint.com/x.pdf"
    assert json.loads(base.calls.last.request.content) == {
        "name": "Geraeteuebergabe",
        "folder": {},
        "@microsoft.graph.conflictBehavior": "fail",
    }
    assert json.loads(person.calls.last.request.content)["name"] == "Muster_Max"
    request = put.calls.last.request
    assert request.url.params["@microsoft.graph.conflictBehavior"] == "replace"
    assert request.headers["authorization"] == "Bearer graph-token"
    assert request.headers["content-type"] == "application/pdf"
    assert request.content == b"%PDF-1.7"


@respx.mock
async def test_upload_error_carries_status_and_code_but_no_body(graph: GraphClient) -> None:
    respx.post(f"{DRIVE_URL}/root/children").respond(201, json={})
    respx.put(f"{DRIVE_URL}/root:/Basis/datei.pdf:/content").respond(
        503, json={"error": {"code": "serviceNotAvailable", "message": "tenant contoso details"}}
    )

    await graph.ensure_folder(SITE, DRIVE, "Basis")
    with pytest.raises(GraphError) as excinfo:
        await graph.upload_file(SITE, DRIVE, "Basis", "datei.pdf", b"x")

    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "serviceNotAvailable"
    assert "contoso" not in str(excinfo.value)


@respx.mock
async def test_folder_creation_failure_is_reported(graph: GraphClient) -> None:
    respx.post(f"{DRIVE_URL}/root/children").respond(403, json={"error": {"code": "accessDenied"}})

    with pytest.raises(GraphError, match="accessDenied"):
        await graph.ensure_folder(SITE, DRIVE, "Basis")


@respx.mock
async def test_network_errors_become_graph_errors(graph: GraphClient) -> None:
    respx.post(f"{DRIVE_URL}/root/children").mock(side_effect=httpx.ConnectError("boom"))

    with pytest.raises(GraphError) as excinfo:
        await graph.ensure_folder(SITE, DRIVE, "Basis")

    assert excinfo.value.status_code is None


@pytest.mark.parametrize("path", ["../x", "a/../b", ""])
async def test_path_traversal_segments_are_refused(graph: GraphClient, path: str) -> None:
    with pytest.raises(ValueError, match="invalid drive path"):
        await graph.upload_file(SITE, DRIVE, path, "..", b"x")


@respx.mock
async def test_send_mail_posts_message_with_pdf_attachment(graph: GraphClient) -> None:
    route = respx.post(f"{GRAPH}/users/it-uebergabe@example.test/sendMail").respond(202)
    message = MailMessage(
        subject="[Geräteübergabe] Gerätetausch – Max Muster – UEB-2026-0042",
        html="<p>Hallo</p>",
        to=("it@example.test", "hr@example.test"),
        cc=("max@example.test",),
        attachments=(Attachment("protokoll.pdf", b"%PDF-1.7"),),
    )

    await GraphMailTransport(graph, "it-uebergabe@example.test").send(message)

    body = json.loads(route.calls.last.request.content)
    assert body["saveToSentItems"] is True
    sent = body["message"]
    assert sent["subject"] == message.subject
    assert sent["body"] == {"contentType": "HTML", "content": "<p>Hallo</p>"}
    assert [r["emailAddress"]["address"] for r in sent["toRecipients"]] == list(message.to)
    assert [r["emailAddress"]["address"] for r in sent["ccRecipients"]] == ["max@example.test"]
    attachment = sent["attachments"][0]
    assert attachment["@odata.type"] == "#microsoft.graph.fileAttachment"
    assert attachment["name"] == "protokoll.pdf"
    assert base64.b64decode(attachment["contentBytes"]) == b"%PDF-1.7"


@respx.mock
async def test_send_mail_failure_becomes_mail_error(graph: GraphClient) -> None:
    respx.post(f"{GRAPH}/users/it-uebergabe@example.test/sendMail").respond(
        403, json={"error": {"code": "ErrorAccessDenied", "message": "mailbox secret details"}}
    )

    with pytest.raises(MailError) as excinfo:
        await GraphMailTransport(graph, "it-uebergabe@example.test").send(
            MailMessage("s", "<p>x</p>", ("it@example.test",))
        )

    assert excinfo.value.status_code == 403
    assert "secret" not in str(excinfo.value)


# -- directory lookup (Entra reconciliation, SPEC §6.2 variant B) --------------------------------


@respx.mock
async def test_directory_lookup_reads_name_mail_and_department(graph: GraphClient) -> None:
    from app.integrations.graph import EntraDirectory
    from app.integrations.persons import DirectoryUser

    route = respx.get(f"{GRAPH}/users/max.muster%23EXT%23@example.test").respond(
        json={
            "displayName": "Max Muster",
            "givenName": "Max",
            "surname": "Muster",
            "mail": "max.muster@example.test",
            "userPrincipalName": "max.muster#EXT#@example.test",
            "department": "Brauerei",
            "jobTitle": "ignored",
        }
    )

    user = await EntraDirectory(graph, include_department=True).lookup(
        "max.muster#EXT#@example.test"
    )

    assert user == DirectoryUser(
        "Max Muster", "max.muster@example.test", "Brauerei", "Max", "Muster"
    )
    request = route.calls.last.request
    assert (
        request.url.params["$select"]
        == "displayName,givenName,surname,mail,userPrincipalName,department"
    )
    assert request.headers["authorization"] == "Bearer graph-token"
    assert request.method == "GET"


@respx.mock
async def test_basic_mode_does_not_ask_for_the_department(graph: GraphClient) -> None:
    from app.integrations.graph import EntraDirectory

    route = respx.get(f"{GRAPH}/users/max@example.test").respond(
        json={"displayName": "Max Muster", "mail": None, "userPrincipalName": "max@example.test"}
    )

    user = await EntraDirectory(graph, include_department=False).lookup("max@example.test")

    assert user is not None
    assert (user.email, user.department) == (None, None)
    assert (
        route.calls.last.request.url.params["$select"]
        == "displayName,givenName,surname,mail,userPrincipalName"
    )


@respx.mock
async def test_directory_lookup_distinguishes_unknown_user_from_missing_permission(
    graph: GraphClient,
) -> None:
    from app.integrations.graph import EntraDirectory
    from app.integrations.persons import PersonLookupError

    respx.get(f"{GRAPH}/users/weg@example.test").respond(
        404, json={"error": {"code": "Request_ResourceNotFound"}}
    )
    respx.get(f"{GRAPH}/users/max@example.test").respond(
        403, json={"error": {"code": "Authorization_RequestDenied", "message": "tenant details"}}
    )
    directory = EntraDirectory(graph, include_department=True)

    assert await directory.lookup("weg@example.test") is None
    with pytest.raises(PersonLookupError) as excinfo:
        await directory.lookup("max@example.test")
    assert excinfo.value.status_code == 403
    assert "tenant" not in str(excinfo.value)


@respx.mock
@pytest.mark.parametrize("upn", [".", "..", "delta", "a/b@example.test", ""])
async def test_directory_never_sends_a_request_for_something_that_is_not_a_upn(
    graph: GraphClient, upn: str
) -> None:
    """httpx would normalise "." to GET /users, the tenant's whole user list."""
    from app.integrations.graph import EntraDirectory
    from app.integrations.persons import PersonLookupError

    route = respx.get(url__startswith=GRAPH).respond(json={"value": []})

    with pytest.raises(PersonLookupError):
        await EntraDirectory(graph, include_department=True).lookup(upn)

    assert route.call_count == 0
