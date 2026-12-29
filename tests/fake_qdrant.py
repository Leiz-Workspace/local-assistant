"""An in-memory Qdrant behind httpx.MockTransport for the ingestion and retrieval adapters.

It implements only the endpoints the adapters call, applies `must` filters exactly (a list
payload matches when it contains the value), and records every request body so tests can
check that each search carries the tenant filter.
"""

import json
import math

import httpx


def matches(payload, condition):
    value = payload.get(condition["key"])
    match = condition["match"]
    if "value" in match:
        return (
            match["value"] in value
            if isinstance(value, list)
            else value == match["value"]
        )
    if "any" in match:
        return value in match["any"]
    raise AssertionError(f"unsupported match {match}")


def selected(points, body_filter):
    must = (body_filter or {}).get("must", [])
    return {
        identifier: point
        for identifier, point in points.items()
        if all(matches(point["payload"], condition) for condition in must)
    }


def cosine(left, right):
    dot = sum(a * b for a, b in zip(left, right))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


class FakeQdrant:
    def __init__(self):
        self.collections = {}
        self.calls = []

    def client(self):
        return httpx.AsyncClient(
            base_url="http://127.0.0.1:6333", transport=httpx.MockTransport(self.handle)
        )

    def reply(self, result, status=200):
        return httpx.Response(status, json={"result": result, "status": "ok"})

    def ranked(self, points, query, using, limit):
        scored = []
        for identifier, point in points.items():
            vector = point["vector"].get(using)
            if vector is None:
                continue
            scored.append((cosine(query, vector), identifier))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return scored[:limit]

    def point_out(self, identifier, point, score, with_payload, with_vector):
        item = {"id": identifier, "version": 1, "score": score}
        if with_payload:
            item["payload"] = point["payload"]
        if with_vector is True:
            item["vector"] = point["vector"]
        elif isinstance(with_vector, list):
            item["vector"] = {name: point["vector"][name] for name in with_vector}
        return item

    def handle(self, request):
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        parts = path.split("/")
        name = parts[2]
        tail = "/".join(parts[3:])
        collection = self.collections.get(name)
        if request.method == "GET" and not tail:
            if collection is None:
                return httpx.Response(404, json={"status": {"error": "not found"}})
            return self.reply(
                {
                    "config": {
                        "params": collection["params"],
                        "metadata": collection["metadata"],
                    },
                    "payload_schema": collection["schema"],
                }
            )
        if request.method == "PUT" and not tail:
            self.collections[name] = dict(
                params={"vectors": body["vectors"]},
                metadata=body.get("metadata"),
                schema={},
                points={},
            )
            return self.reply(True)
        if collection is None:
            return httpx.Response(404, json={"status": {"error": "not found"}})
        points = collection["points"]
        if tail == "index":
            schema = body["field_schema"]
            entry = {"data_type": schema if isinstance(schema, str) else schema["type"]}
            if isinstance(schema, dict) and schema.get("is_tenant"):
                entry["params"] = {"is_tenant": True}
            collection["schema"][body["field_name"]] = entry
            return self.reply({"status": "completed"})
        if tail == "points" and request.method == "PUT":
            for point in body["points"]:
                points[point["id"]] = dict(
                    vector=point["vector"], payload=point["payload"]
                )
            return self.reply({"status": "completed"})
        if tail == "points/scroll":
            chosen = sorted(selected(points, body.get("filter")))
            start = chosen.index(body["offset"]) if "offset" in body else 0
            page = chosen[start : start + body["limit"]]
            following = (
                chosen[start + body["limit"]]
                if start + body["limit"] < len(chosen)
                else None
            )
            return self.reply(
                {
                    "points": [
                        {
                            k: v
                            for k, v in self.point_out(
                                i, points[i], 0, True, True
                            ).items()
                            if k != "score"
                        }
                        for i in page
                    ],
                    "next_page_offset": following,
                }
            )
        if tail == "points/count":
            return self.reply({"count": len(selected(points, body.get("filter")))})
        if tail == "points/delete":
            for identifier in selected(points, body.get("filter")):
                del points[identifier]
            return self.reply({"status": "completed"})
        if tail == "points/payload":
            for point in selected(points, body.get("filter")).values():
                point["payload"].update(body["payload"])
            return self.reply({"status": "completed"})
        if tail == "points/query":
            return self.reply({"points": self.query(points, body)})
        raise AssertionError(f"unexpected {request.method} {path}")

    def query(self, points, body):
        pool = selected(points, body.get("filter"))
        limit = body["limit"]
        ranked = self.ranked(pool, body["query"], body["using"], limit)
        return [
            self.point_out(
                i, points[i], score, body.get("with_payload"), body.get("with_vector")
            )
            for score, i in ranked
        ]
