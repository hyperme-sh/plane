import base64
import time
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric import mldsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException

from hypermesh_service import lab_controller as lab


@pytest.mark.parametrize("kind", [mldsa.MLDSA44PrivateKey, mldsa.MLDSA65PrivateKey, mldsa.MLDSA87PrivateKey])
def test_lab_signature_contract(monkeypatch, kind):
    key = kind.generate()
    public = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    monkeypatch.setenv("PLANE_TEST_LAB_CONTROLLER_SPKI", base64.b64encode(public).decode())
    monkeypatch.setattr(lab, "aliases", lambda: ["macmini-1"])
    now = int(time.time())
    fields = dict(alias="macmini-1", issued=now, signature="")
    device, operation = uuid4(), uuid4()
    for request in (lab.LabRequest(**fields), lab.LabRequest(**fields, device_id=device),
                    *(lab.MaintenanceRequest(**fields, device_id=device, operation=operation, action=action)
                      for action in ("acquire", "release"))):
        payload = request.model_dump()
        payload["signature"] = base64.b64encode(key.sign(request.message())).decode()
        body = type(request).model_validate(payload)
        lab.authorize(body, lab.TENANT, now)
        for change in (dict(issued=now - 1), dict(signature="invalid!"), dict(device_id=uuid4())):
            with pytest.raises(HTTPException) as error:
                lab.authorize(body.model_copy(update=change), lab.TENANT, now)
            assert error.value.status_code == 401
