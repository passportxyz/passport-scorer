from ninja_extra import NinjaExtraAPI, status
from ninja_extra.exceptions import APIException

import api_logging as logging
from registry.exceptions import NotFoundApiException
from tos.models import Tos, TosAcceptanceProof
from tos.schema import TosAccepted, TosSigned, TosToSign

log = logging.getLogger(__name__)

api = NinjaExtraAPI(urls_namespace="tos")


def check_tos_accepted(tos_type: str, address: str) -> TosAccepted:
    return TosAccepted(
        accepted=TosAcceptanceProof.has_accepted(address.lower(), tos_type)
    )


def get_tos_to_sign(tos_type: str, address: str) -> TosToSign:
    try:
        text, nonce = Tos.get_message_with_nonce(tos_type)
    except Tos.DoesNotExist:
        raise NotFoundApiException("No active terms of service for this type")
    return TosToSign(text=text, nonce=nonce)


def accept_tos(payload: TosSigned) -> None:
    try:
        accepted = Tos.accept(payload.tos_type, payload.nonce, payload.signature)
    except Tos.DoesNotExist:
        raise NotFoundApiException("No active terms of service for this type")
    if accepted:
        return
    raise APIException(
        "Failed to process the tos acceptance proof", status.HTTP_400_BAD_REQUEST
    )
