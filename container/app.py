"""
OTA Pipeline — Container entry point (Flask + gunicorn on ECS Fargate)

Deliberately mirrors serverless/handler.py so the ONLY variable between the
two experiment arms is the execution substrate. Same 3-stage pipeline
(shared.pipeline.process_ota), same DynamoDB audit write, same EMF metrics.

Routes:
    POST /ota              — run the 3-stage OTA pipeline, write audit record
    GET  /ota/{vehicleId}  — fetch OTA decision history for a vehicle
    GET  /health           — ALB health check
"""

import os
import json
import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key
from flask import Flask, request, jsonify

from shared.pipeline import process_ota

TABLE_NAME       = os.environ.get("TABLE_NAME", "OTAAuditContainer")
REGION           = os.environ.get("AWS_DEFAULT_REGION", os.environ.get("AWS_REGION", "eu-west-1"))
METRIC_NAMESPACE = "OTA/Container"

app = Flask(__name__)
_dynamodb = boto3.resource("dynamodb", region_name=REGION)
_table = _dynamodb.Table(TABLE_NAME)


def _emit_emf(result: dict) -> None:
    """
    Write a CloudWatch EMF line to stdout. The ECS awslogs driver ships it to
    CloudWatch Logs, which auto-extracts the metrics — the same near-zero-cost
    path Lambda powertools uses, kept off the response hot path.
    """
    status = result["status"]
    values = {
        "AcceptedRequests": 1 if status == "accepted" else 0,
        "RejectedRequests": 0 if status == "accepted" else 1,
    }
    for stage in ("auth", "signature", "dispatch", "total"):
        if stage in result.get("timings", {}):
            values[f"Latency_{stage}"] = result["timings"][stage] * 1000

    metric_defs = [
        {"Name": k, "Unit": "Milliseconds" if k.startswith("Latency_") else "Count"}
        for k in values
    ]
    emf = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": METRIC_NAMESPACE,
                "Dimensions": [[]],
                "Metrics": metric_defs,
            }],
        },
        **values,
    }
    print(json.dumps(emf), flush=True)


def _validate_request(payload: dict) -> tuple[bool, str]:
    for field in ("vehicleId", "auth_token", "package", "signature", "public_key"):
        if field not in payload:
            return False, f"Missing required field: {field}"
    if not str(payload["vehicleId"]).strip():
        return False, "Field 'vehicleId' cannot be empty"
    return True, ""


@app.get("/health")
def health():
    return {"status": "ok"}, 200


@app.post("/ota")
def post_ota():
    payload = request.get_json(force=True, silent=True) or {}

    is_valid, error_msg = _validate_request(payload)
    if not is_valid:
        return jsonify({"error": error_msg}), 400

    # the only compute this handler does — identical to the Lambda path
    result = process_ota(payload)
    _emit_emf(result)

    timestamp = datetime.now(timezone.utc).isoformat()
    audit_item = {
        "vehicleId": payload["vehicleId"],
        "timestamp": timestamp,
        "status":    result["status"],
        "timings":   {k: str(v) for k, v in result.get("timings", {}).items()},
    }
    if result["status"] == "accepted":
        audit_item["wave"]        = result["wave"]
        audit_item["dispatch_at"] = result["dispatch_at"]
    else:
        audit_item["stage_failed"] = result.get("stage_failed")
        audit_item["reason"]       = result.get("reason")

    try:
        _table.put_item(Item=audit_item)
    except Exception as exc:  # audit write must not sink the request
        app.logger.error("audit write failed: %s", exc)

    status_code = 200 if result["status"] == "accepted" else 403
    return jsonify(result), status_code


@app.get("/ota/<vehicleId>")
def get_ota_history(vehicleId: str):
    resp = _table.query(
        KeyConditionExpression=Key("vehicleId").eq(vehicleId),
        ScanIndexForward=False,
        Limit=10,
    )
    items = resp.get("Items", [])
    if not items:
        return jsonify({"message": "No OTA records found", "vehicleId": vehicleId}), 404
    return jsonify({"vehicleId": vehicleId, "records": items, "count": len(items)}), 200


if __name__ == "__main__":
    # local dev only; production uses gunicorn (see gunicorn.conf.py)
    app.run(host="0.0.0.0", port=8080)
