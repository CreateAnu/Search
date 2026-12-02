from __future__ import annotations

from controllers.request_helpers import dataset_id_from_json, dataset_ids_from_args
from services.dataset_session import DatasetSessionManager


async def get_persons(sessions: DatasetSessionManager, args: dict) -> dict:
    folder_name = (args.get("folder_name") or "").strip()
    dataset_ids = dataset_ids_from_args(args, sessions)

    persons = []
    for dataset_id in dataset_ids:
        bundle = await sessions.get_or_build(dataset_id)
        persons.extend(await bundle.person_service.get_roster(folder_name))
    persons.sort(key=lambda p: -p.count)

    return {
        "persons": [p.to_dict() for p in persons],
        "folder_name": folder_name,
        "dataset_ids": dataset_ids,
    }


async def label_person(sessions: DatasetSessionManager, data: dict) -> dict:
    # Single-dataset: person_id is only meaningful within the dataset it
    # came from, so the caller must echo back the dataset_id it got from
    # GET /persons (falls back to the first active dataset otherwise).
    bundle = await sessions.get_or_build(dataset_id_from_json(data, sessions))
    person_id = data.get("person_id", "").strip()
    name = data.get("name", "").strip()
    bundle.person_service.label_person(person_id, name)
    return {"person_id": person_id, "name": name, "status": "ok"}
