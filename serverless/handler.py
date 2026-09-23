"""
OTA Pipeline Handler — Lambda entry point

POST /ota              — run the 3-stage OTA pipeline, write audit record
GET  /ota/{vehicleId}  — fetch OTA decision history for a vehicle
"""

import os
from datetime import datetime, timezone

import boto3
from aws_lambda_powertools import Logger, Tracer, Metrics
from aws_lambda_powertools.event_handler import APIGatewayRestResolver
from aws_lambda_powertools.utilities.typing import LambdaContext
from aws_lambda_powertools.metrics import MetricUnit

from shared.pipeline import process_ota

logger = Logger()
tracer = Tracer()
metrics = Metrics(namespace="Fleetlyx")
ota_metrics = Metrics(namespace="OTA/Serverless")
app = APIGatewayRestResolver()

dynamodb = boto3.resource("dynamodb")
TABLE_NAME = os.environ.get("TABLE_NAME", "OTAAudit")


def _validate_request(payload: dict) -> tuple[bool, str]:
    # make sure all fields process_ota needs are present before calling it
    for field in ("vehicleId", "auth_token", "package", "signature", "public_key"):
        if field not in payload:
            return False, f"Missing required field: {field}"
    if not payload["vehicleId"].strip():
        return False, "Field 'vehicleId' cannot be empty"
    return True, ""


def _emit_ota_metrics(result: dict) -> None:
    status = result["status"]

    ota_metrics.add_metric(name="AcceptedRequests", unit=MetricUnit.Count, value=1 if status == "accepted" else 0)
    ota_metrics.add_metric(name="RejectedRequests", unit=MetricUnit.Count, value=0 if status == "accepted" else 1)

    if status == "rejected":
        stage = result.get("stage_failed", "unknown")
        ota_metrics.add_metric(name=f"RejectedAt_{stage}", unit=MetricUnit.Count, value=1)

    for stage in ("auth", "signature", "dispatch", "total"):
        if stage in result.get("timings", {}):
            ota_metrics.add_metric(
                name=f"Latency_{stage}",
                unit=MetricUnit.Milliseconds,
                value=result["timings"][stage] * 1000,
            )


@app.post("/ota")
@tracer.capture_method
def post_ota():
    payload = app.current_event.json_body

    is_valid, error_msg = _validate_request(payload)
    if not is_valid:
        metrics.add_metric(name="ValidationErrors", unit=MetricUnit.Count, value=1)
        return {"error": error_msg}, 400

    # run the 3-stage pipeline — this is the only compute this handler does
    result = process_ota(payload)
    _emit_ota_metrics(result)

    # write audit record regardless of outcome — rejected decisions matter for RQ2
    timestamp = datetime.now(timezone.utc).isoformat()
    audit_item = {
        "vehicleId":   payload["vehicleId"],
        "timestamp":   timestamp,
        "status":      result["status"],
        "timings":     {k: str(v) for k, v in result.get("timings", {}).items()},
    }
    if result["status"] == "accepted":
        audit_item["wave"]        = result["wave"]
        audit_item["dispatch_at"] = result["dispatch_at"]
    else:
        audit_item["stage_failed"] = result.get("stage_failed")
        audit_item["reason"]       = result.get("reason")

    dynamodb.Table(TABLE_NAME).put_item(Item=audit_item)

    logger.info("OTA decision recorded", extra={"vehicleId": payload["vehicleId"], "status": result["status"]})

    status_code = 200 if result["status"] == "accepted" else 403
    return result, status_code


@app.get("/ota/<vehicleId>")
@tracer.capture_method
def get_ota_history(vehicleId: str):
    response = dynamodb.Table(TABLE_NAME).query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key("vehicleId").eq(vehicleId),
        ScanIndexForward=False,
        Limit=10,
    )
    items = response.get("Items", [])
    if not items:
        return {"message": "No OTA records found", "vehicleId": vehicleId}, 404

    return {"vehicleId": vehicleId, "records": items, "count": len(items)}


@logger.inject_lambda_context
@tracer.capture_lambda_handler
@metrics.log_metrics(capture_cold_start_metric=True)
@ota_metrics.log_metrics
def lambda_handler(event: dict, context: LambdaContext) -> dict:
    return app.resolve(event, context)
