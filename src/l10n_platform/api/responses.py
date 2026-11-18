from fastapi import Request


def result(request: Request, data, **meta):
    return {"data": data, "meta": {"request_id": request.state.request_id, **meta}}
