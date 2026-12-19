import dataclasses
from unittest.mock import MagicMock

from pydantic import BaseModel

from agency_swarm.utils.serialization import serialize


class DummyModel:
    def __init__(self, value: str):
        self.value = value


def test_serialize_handles_basic_values_and_objects():
    @dataclasses.dataclass
    class Payload:
        name: str
        count: int

    payload = Payload(name="test", count=3)
    obj = DummyModel(value="42")

    serialized = serialize({"payload": payload, "wrapped": obj, "items": [1, True]})

    assert serialized["payload"] == {"name": "test", "count": "3"}
    assert serialized["wrapped"] == {"value": "42"}
    assert serialized["items"] == ["1", "True"]


def test_serialize_handles_nested_models_and_mocks():
    class Model(BaseModel):
        number: int

    nested = Model(number=7)
    agent = MagicMock()
    agent.name = "Coach"
    agent.model = "gpt-5.6-luna"

    serialized = serialize({"nested": nested, "agent": agent})

    assert serialized["nested"] == {"number": "7"}
    assert serialized["agent"]["name"] == "Coach"
    assert serialized["agent"]["model"] == "gpt-5.6-luna"
    assert "method_calls" in serialized["agent"]


def test_serialize_handles_circular_containers_and_sets():
    import json

    circular_list = []
    circular_list.append(circular_list)
    circular_dict = {}
    circular_dict["self"] = circular_dict

    serialized_list = serialize(circular_list, string_output=False)
    serialized_dict = serialize(circular_dict, string_output=False)
    serialized_set = serialize({"tags": {"urgent"}}, string_output=False)

    assert len(serialized_list) == 1
    assert isinstance(serialized_list[0], str)
    assert isinstance(serialized_dict["self"], str)
    assert serialized_set == {"tags": ["urgent"]}
    json.dumps(serialized_list)
    json.dumps(serialized_dict)
    json.dumps(serialized_set)


def test_serialize_keeps_shared_non_circular_values():
    shared = {"count": 1}

    assert serialize([shared, shared], string_output=False) == [{"count": 1}, {"count": 1}]
