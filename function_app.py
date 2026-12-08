import base64
import hashlib
import hmac
import logging
import os
from datetime import datetime, timezone
from tempfile import SpooledTemporaryFile
from urllib.parse import urlparse
from uuid import uuid4

import azure.functions as func
import requests
from azure.identity import ManagedIdentityCredential
from azure.storage.blob import BlobServiceClient, ContentSettings
from pdfminer.pdfdocument import (
    PDFPasswordIncorrect,
    PDFTextExtractionNotAllowed,
)
from pdfminer.pdfparser import PDFSyntaxError
from pdfminer.psparser import PSEOF, PSSyntaxError

from order_pdf_parser import extract_order

app = func.FunctionApp()

MAX_PDF_BYTES = 20 * 1024 * 1024

DOCUMENT_ERRORS = (
    ValueError,
    PDFPasswordIncorrect,
    PDFTextExtractionNotAllowed,
    PDFSyntaxError,
    PSEOF,
    PSSyntaxError,
)


def discard_pdf(media_id: str, reason: str) -> None:
    logging.warning(
        "WhatsApp: PDF descartado. media_id=%s motivo=%s",
        media_id,
        reason,
    )


def save_pdf(service: BlobServiceClient, message: dict) -> None:
    document = message["document"]
    media_id = document["id"]
    token = os.environ["WHATSAPP_ACCESS_TOKEN"]
    headers = {"Authorization": f"Bearer {token}"}

    if not media_id.isdigit():
        raise ValueError("Identificador de adjunto inválido")

    # Obtener una URL nueva para descargar el archivo.
    with requests.get(
        f"https://graph.facebook.com/v27.0/{media_id}",
        headers=headers,
        timeout=(10, 30),
    ) as response:
        response.raise_for_status()
        media = response.json()

    if media.get("mime_type") != "application/pdf":
        discard_pdf(media_id, "El adjunto no es un PDF")
        return

    if int(media.get("file_size", 0)) > MAX_PDF_BYTES:
        discard_pdf(media_id, "El PDF supera el límite de 20 MB")
        return

    media_url = media["url"]
    parsed_url = urlparse(media_url)
    hostname = parsed_url.hostname or ""

    # El token solo se envía a los dominios de descarga de Meta.
    if (
        parsed_url.scheme != "https"
        or not (
            hostname == "lookaside.fbsbx.com"
            or hostname.endswith(".fbcdn.net")
        )
    ):
        raise ValueError("Dominio de descarga inesperado")

    with SpooledTemporaryFile(max_size=2 * 1024 * 1024) as file:
        size = 0
        digest = hashlib.sha256()

        with requests.get(
            media_url,
            headers=headers,
            stream=True,
            allow_redirects=False,
            timeout=(10, 60),
        ) as response:
            response.raise_for_status()

            if response.status_code != 200:
                raise ValueError("Respuesta de descarga inesperada")

            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue

                size += len(chunk)

                if size > MAX_PDF_BYTES:
                    discard_pdf(
                        media_id,
                        "El PDF supera el límite de 20 MB",
                    )
                    return

                digest.update(chunk)
                file.write(chunk)

        # Un fallo de integridad puede deberse a la transferencia:
        # se propaga como error técnico para permitir el reintento.
        expected_hash = document.get("sha256")
        actual_hash = base64.b64encode(
            digest.digest()
        ).decode("ascii")

        if expected_hash and not hmac.compare_digest(
            actual_hash, expected_hash
        ):
            raise ValueError("El hash del PDF no coincide")

        file.seek(0)

        if file.read(5) != b"%PDF-":
            discard_pdf(
                media_id,
                "El archivo no tiene cabecera PDF",
            )
            return

        # Validar la plantilla antes de guardar el documento.
        file.seek(0)

        try:
            order = extract_order(file.read())
        except DOCUMENT_ERRORS as exc:
            # Los ValueError del extractor contienen motivos
            # controlados. Para errores de la librería no registrar
            # contenido interno del documento.
            reason = (
                str(exc)
                if isinstance(exc, ValueError)
                else f"PDF no legible o protegido ({type(exc).__name__})"
            )
            discard_pdf(media_id, reason)
            return

        logging.info(
            "WhatsApp: pedido validado. "
            "media_id=%s lineas=%s parser_version=%s",
            media_id,
            len(order["lines"]),
            order["parser_version"],
        )

        # La validación ha consumido el archivo.
        # Volver al principio antes de subirlo.
        file.seek(0)

        blob_name = f"documents/{media_id}.pdf"

        blob = service.get_blob_client(
            container=os.environ["AZURE_STORAGE_CONTAINER"],
            blob=blob_name,
        )

        blob.upload_blob(
            file,
            overwrite=True,
            content_settings=ContentSettings(
                content_type="application/pdf"
            ),
            metadata={"whatsapp_media_id": media_id},
        )

    logging.info("WhatsApp: PDF guardado en %s", blob_name)


@app.route(
    route="health",
    methods=["GET"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
def health(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse(
        "graxiano-receipts OK",
        status_code=200,
    )


@app.route(
    route="whatsapp",
    methods=["GET"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
def whatsapp_verify(req: func.HttpRequest) -> func.HttpResponse:
    expected_token = os.environ.get("WHATSAPP_VERIFY_TOKEN")
    received_token = req.params.get("hub.verify_token")
    challenge = req.params.get("hub.challenge")

    if (
        expected_token
        and req.params.get("hub.mode") == "subscribe"
        and received_token == expected_token
        and challenge
    ):
        return func.HttpResponse(
            challenge,
            mimetype="text/plain",
            status_code=200,
        )

    return func.HttpResponse(
        "Verificación rechazada",
        status_code=403,
    )


@app.route(
    route="whatsapp",
    methods=["POST"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
def whatsapp_receive(req: func.HttpRequest) -> func.HttpResponse:
    secret = os.environ.get("META_APP_SECRET")

    if not secret:
        logging.error("Falta configurar META_APP_SECRET")
        return func.HttpResponse(
            "Error de configuración",
            status_code=500,
        )

    body = req.get_body()
    received_signature = req.headers.get(
        "X-Hub-Signature-256", ""
    )

    expected_signature = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(
        expected_signature.encode("ascii"),
        received_signature.encode("utf-8"),
    ):
        return func.HttpResponse(
            "Firma inválida",
            status_code=403,
        )

    try:
        payload = req.get_json()
    except ValueError:
        return func.HttpResponse(
            "JSON inválido",
            status_code=400,
        )

    if not isinstance(payload, dict):
        return func.HttpResponse(
            "Se esperaba un objeto JSON",
            status_code=400,
        )

    try:
        credential = ManagedIdentityCredential(
            client_id=os.environ["AZURE_CLIENT_ID"]
        )

        now = datetime.now(timezone.utc)
        blob_name = (
            f"raw/{now:%Y/%m/%d}/"
            f"{now:%H%M%S}_{uuid4().hex}.json"
        )

        with credential:
            with BlobServiceClient(
                account_url=os.environ["AZURE_STORAGE_ACCOUNT_URL"],
                credential=credential,
            ) as service:
                # Conservar el evento JSON.
                # Los PDF descartados no se suben a Blob.
                blob = service.get_blob_client(
                    container=os.environ["AZURE_STORAGE_CONTAINER"],
                    blob=blob_name,
                )

                blob.upload_blob(
                    body,
                    overwrite=False,
                    content_settings=ContentSettings(
                        content_type="application/json"
                    ),
                )

                logging.info(
                    "WhatsApp: evento guardado en %s",
                    blob_name,
                )

                for entry in payload.get("entry", []):
                    for change in entry.get("changes", []):
                        value = change.get("value", {})

                        for message in value.get("messages", []):
                            if (
                                message.get("type") == "document"
                                and message.get("document", {}).get(
                                    "mime_type"
                                ) == "application/pdf"
                            ):
                                save_pdf(service, message)

    except Exception as exc:
        # Registrar solo el tipo de error:
        # no exponer tokens ni URLs de descarga.
        logging.error(
            "WhatsApp: fallo técnico al procesar el evento. tipo=%s",
            type(exc).__name__,
        )
        return func.HttpResponse(
            "Error al procesar el evento",
            status_code=500,
        )

    return func.HttpResponse(
        "EVENT_RECEIVED",
        status_code=200,
    )