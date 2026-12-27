"""Runtime channels approved by Plane or deployment policy."""
import os

from hypermesh_service.service_channels import document, reference


# Owner-published moving workload channel for the seeded AGX and NX catalog rows.
SEEDED_LLAMA_REPOSITORY = "ghcr.io/hyperme-sh/llama-runtime"
SEEDED_LLAMA_RUNTIME = SEEDED_LLAMA_REPOSITORY + ":latest"


def runtime_image(value):
    raw = os.environ.get('HYPERMESH_RUNTIME_IMAGE_REPOSITORIES', '')
    if len(raw) > 65536:
        raise ValueError('Runtime repository policy is unavailable')
    repositories = document(raw) if raw.strip() else []
    if (not isinstance(repositories, list) or len(repositories) > 32
            or any(not isinstance(item, str) for item in repositories)
            or len(set(repositories)) != len(repositories)):
        raise ValueError('Runtime repository policy is unavailable')
    for repository in repositories:
        reference(repository + ":test", repository)
    for repository in (SEEDED_LLAMA_REPOSITORY, *repositories):
        try:
            return reference(value, repository)
        except ValueError:
            continue
    raise ValueError('Runtime image must use an approved repository and explicit tag')


def normalize_runtime_image(value, field):
    if isinstance(value, dict) and 'runtime_image' in value:
        if field in value:
            raise ValueError('Ambiguous runtime image fields')
        value = dict(value)
        value[field] = runtime_image(value.pop('runtime_image'))
    return value


def runtime_image_ok(value):
    try:
        runtime_image(value)
        return True
    except ValueError:
        return False



def stored_image_to_wire(value):
    """Project a stored certification record without changing its hashed keys."""
    if not isinstance(value, dict) or "image_digest" not in value:
        return value
    return {("image_ref" if key == "image_digest" else key): item for key, item in value.items()}
