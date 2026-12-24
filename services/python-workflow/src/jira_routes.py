"""Jira 领取内部接口与配置中心台账查询接口。"""

import json

from starlette.responses import JSONResponse
from starlette.routing import Route


async def internal_jira(request):
    from workflow_gateway import _validate_internal_write, _database_call, _internal_error_response
    try:
        gateway, supervisor, workflow_id, lease = await _validate_internal_write(request)
        if request.method == "GET":
            result = await _database_call(gateway.store.jira_context, workflow_id)
        else:
            value = await request.json()
            if not isinstance(value, dict):
                raise ValueError("请求体必须是对象。")
            result = await _database_call(gateway.store.jira_update, workflow_id,
                value.get("operation"), value.get("payload"), sidecar_supervisor_id=supervisor, lease_token=lease)
        return JSONResponse(result)
    except (ValueError, RuntimeError, PermissionError, json.JSONDecodeError) as error:
        return _internal_error_response(error)


async def jira_runs(request):
    from workflow_gateway import _database_call, _internal_error_response
    try:
        before = request.query_params.get("before")
        return JSONResponse(await _database_call(request.app.state.gateway.store.jira_runs,
            request.query_params.get("groupId"), before=int(before) if before is not None else None,
            page=int(request.query_params["page"]) if "page" in request.query_params else None,
            limit=int(request.query_params.get("pageSize", request.query_params.get("limit", "50"))), sop_id=request.query_params.get("sopId", "")))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_capacity(request):
    """容量为提交建议；实际派发仍在中央写事务中原子占用机器。"""
    from workflow_gateway import _database_call, _internal_error_response, SIDECAR_LEASE_TIMEOUT_SEC
    from workflow_jira import compatible_agent
    try:
        gateway = request.app.state.gateway
        spec = gateway.store.normalize_spec(await request.json())
        if not spec.get("jira"):
            raise ValueError("批量容量查询仅支持 Jira 分组 SOP。")
        claims = await _database_call(gateway.store.machine_claims)
        candidates = (await gateway._eligible_group_executors([spec]))[spec["workflowId"]]
        rows = await _database_call(gateway.registry.rows)
        supervisors = []
        for key, row in rows.items():
            agent = gateway.registry.config_from_row(key, row)
            if (key in claims or row["test_status"] != "passed" or not agent.enabled
                    or (not spec.get("projectProfile") and not compatible_agent(agent)) or "supervisor" not in agent.capabilities):
                continue
            if agent.orchestration_mode == "remote_sidecar":
                state = await _database_call(gateway.store.sidecar_status, key, timeout_sec=SIDECAR_LEASE_TIMEOUT_SEC)
            else:
                state = gateway._supervisor_runtime.get(key, {})
            if state.get("connectionStatus") == "online":
                supervisors.append(key)
        count = 0
        # 优先使用纯监督机，为双角色机器保留执行位置。
        available = set(candidates)
        used = set()
        for supervisor in sorted(supervisors, key=lambda key: (key in candidates, key)):
            if supervisor in used:
                continue
            executors = available - {supervisor}
            if not executors:
                continue
            executor = min(executors, key=lambda key: (key in supervisors, key))
            used.update((supervisor, executor))
            available.difference_update((supervisor, executor))
            count += 1
        pending = await _database_call(gateway.store.pending_allocation_specs)
        # 同一任务尚有排队项时合并下一次触发。其他组不可运行的队列不能阻塞本组空闲机器。
        waiting = any(item.get("taskDefinitionId") == spec.get("taskDefinitionId")
                      and item.get("debugExecutorId") == spec.get("debugExecutorId") for item in pending)
        return JSONResponse({"capacity": 0 if waiting else min(100, count)})
    except (ValueError, RuntimeError, json.JSONDecodeError) as error:
        return _internal_error_response(error)


async def project_profile_edit_token(request):
    from project_profiles import edit_token
    from workflow_gateway import _database_call, _internal_error_response
    if not request.client or request.client.host not in ('127.0.0.1', '::1'):
        return JSONResponse({'error': '编辑凭据请通过本机配置中心访问。'}, status_code=403)
    try:
        result = await _database_call(edit_token, request.app.state.gateway.store,
                                      request.path_params['identifier'], await request.json())
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def issue_sop_bindings(request):
    from project_intake import issue_sops
    from workflow_gateway import _database_call
    result = await _database_call(issue_sops, request.app.state.gateway.store)
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


async def withdraw_intake_target(request):
    from project_intake import withdraw_target
    from workflow_gateway import _database_call, _internal_error_response
    try:
        return JSONResponse(await _database_call(withdraw_target, request.app.state.gateway.store, await request.json()))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def project_profiles(request):
    from project_profiles import manage
    from workflow_gateway import _database_call, _internal_error_response
    try:
        result = await _database_call(manage, request.app.state.gateway.store, request.method,
            request.path_params.get('identifier'), request.query_params.get('groupId'),
            None if request.method == 'GET' else await request.json())
        return JSONResponse(result)
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


def jira_routes():
    from project_intake import intake_route
    return [Route('/internal/v1/intake/{workflow_id}',intake_route,methods=['GET','POST']),
            Route('/jira-issue-sops', issue_sop_bindings, methods=['GET']),
            Route('/project-profiles', project_profiles, methods=['GET','POST']),
            Route('/project-profiles/{identifier}', project_profiles, methods=['GET','PUT']),
            Route('/project-profiles/{identifier}/edit-token', project_profile_edit_token, methods=['POST']),
            Route('/jira-statistics', jira_statistics, methods=['GET']),
            Route('/jira-statistics/items', jira_statistics, methods=['GET']),
            Route('/jira-intake-targets', jira_intake_targets, methods=['POST']),
            Route('/jira-intake-targets/withdraw', withdraw_intake_target, methods=['POST']),
            Route('/jira-accounts', jira_accounts, methods=['GET', 'POST']),
            Route('/jira-accounts/{account_id}', jira_accounts, methods=['GET', 'PUT', 'DELETE']),
            Route('/jira-accounts/{account_id}/collection-status', jira_collection_status, methods=['GET']),
            Route('/jira-accounts/{account_id}/options', jira_account_options, methods=['GET']),
            Route('/jira-accounts/{account_id}/test', jira_accounts, methods=['POST']),
            Route('/jira-collections', jira_collection_records, methods=['GET']),
            Route('/jira-collections', jira_collection, methods=['POST']),
            Route('/jira-collections/{request_id}', jira_collection, methods=['GET', 'DELETE']),
            Route('/jira-reservations', jira_reservation, methods=['POST']),
            Route('/jira-pool', jira_pool_board, methods=['GET']),
            Route('/jira-pool/{item_id:int}', jira_pool_remove, methods=['DELETE']),
            Route("/internal/v1/workflows/{workflow_id}/jira", internal_jira, methods=["GET", "POST"]),
            Route("/jira-runs", jira_runs, methods=["GET"]),
            Route("/jira-runs/{workflow_id}", jira_run_detail, methods=["GET"]),
            Route("/jira-capacity", jira_capacity, methods=["POST"])]


async def jira_collection_records(request):
    from workflow_gateway import _database_call, _internal_error_response
    from jira_pool import collection_records
    params = request.query_params
    try:
        return JSONResponse(await _database_call(collection_records, request.app.state.gateway.store,
            params.get('groupId', ''), params.get('sopId', ''), params.get('kind', 'poll'),
            int(params.get('page', '1')), int(params.get('pageSize', '10'))))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_collection(request):
    from workflow_gateway import _database_call, _internal_error_response
    import jira_pool
    try:
        store = request.app.state.gateway.store
        request_id = request.path_params.get('request_id')
        if request.method == 'DELETE':
            await _database_call(jira_pool.cancel, store, request_id)
            return JSONResponse({'cancelled': True})
        if request.method == 'GET':
            return JSONResponse(await _database_call(jira_pool.collection, store, request_id))
        return JSONResponse(await _database_call(jira_pool.request_collection, store, await request.json()), status_code=202)
    except (ValueError, KeyError, TypeError, RuntimeError) as error:
        return _internal_error_response(ValueError('采集请求无效。') if isinstance(error, (KeyError, TypeError)) else error)


async def jira_reservation(request):
    from workflow_gateway import _database_call, _internal_error_response
    import jira_pool
    try:
        body = await request.json()
        value = await _database_call(jira_pool.reserve, request.app.state.gateway.store,
            body['requestId'], body['reservationId'])
        if value and not await jira_pool.verify_reservation(request.app.state.gateway, value):
            return JSONResponse({'reservation': None, 'state': 'waiting_verification'})
        return JSONResponse({'reservation': value})
    except (ValueError, KeyError, TypeError, RuntimeError) as error:
        return _internal_error_response(ValueError('预约请求无效。') if isinstance(error, (KeyError, TypeError)) else error)


async def jira_pool_remove(request):
    from workflow_gateway import _database_call, _internal_error_response
    from jira_pool import remove_issue
    try:
        return JSONResponse(await _database_call(remove_issue, request.app.state.gateway.store,
            request.path_params['item_id'], request.query_params.get('groupId', ''),
            request.query_params.get('sopId', '')))
    except (ValueError, LookupError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_pool_board(request):
    from workflow_gateway import _database_call, _internal_error_response
    from jira_pool import board
    try:
        before = request.query_params.get('before')
        include_collections = request.query_params.get('includeCollections', 'true')
        if include_collections not in ('true', 'false'):
            raise ValueError('采集记录开关无效。')
        return JSONResponse(await _database_call(board, request.app.state.gateway.store,
            request.query_params.get('groupId', ''), int(before) if before else None, int(request.query_params.get('pageSize', '50')),
            request.query_params.get('project', ''), request.query_params.get('task', ''), request.query_params.get('state', ''), request.query_params.get('sopId', ''),
            page=int(request.query_params['page']) if 'page' in request.query_params else None,
            collection_page=int(request.query_params['collectionPage']) if 'collectionPage' in request.query_params else None,
            collection_limit=int(request.query_params.get('collectionPageSize', '20')),
            start_date=request.query_params.get('startDate'), end_date=request.query_params.get('endDate'),
            include_collections=include_collections == 'true'))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_run_detail(request):
    import uuid
    from workflow_gateway import _database_call, _internal_error_response
    from jira_pool import execution_detail
    try:
        try:
            workflow_id = str(uuid.UUID(request.path_params['workflow_id']))
        except ValueError:
            raise ValueError('运行编号无效。') from None
        result = await _database_call(execution_detail, request.app.state.gateway.store, workflow_id)
        if result is None:
            return JSONResponse({'error': '未找到 Jira 运行记录。'}, status_code=404)
        return JSONResponse(result)
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_accounts(request):
    import jira_accounts as accounts
    from workflow_gateway import _database_call, _internal_error_response
    try:
        store = request.app.state.gateway.store
        identifier = request.path_params.get('account_id')
        if request.method == 'GET':
            if identifier:
                with store._connect() as db:
                    return JSONResponse(accounts.public(accounts.get(db, identifier)))
            return JSONResponse(await _database_call(accounts.listing, store, request.query_params.get('groupId')))
        if request.method == 'DELETE':
            return JSONResponse(await _database_call(accounts.delete, store, identifier, int(request.query_params.get('version', '0'))))
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError('请求体必须是对象。')
        if request.url.path.endswith('/test'):
            return JSONResponse(await _database_call(accounts.detect, store, identifier, body.get('version')))
        return JSONResponse(await _database_call(accounts.save, store, identifier, body), status_code=201 if identifier is None else 200)
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_intake_targets(request):
    from workflow_gateway import _database_call, _internal_error_response
    from project_intake import sync_targets
    try:
        return JSONResponse(await _database_call(sync_targets, request.app.state.gateway.store, await request.json()))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_statistics(request):
    from workflow_gateway import _database_call, _internal_error_response
    from jira_statistics import statistics
    try:
        q = request.query_params
        by_sop = q.get('bySop', 'false')
        if by_sop not in ('true', 'false'):
            raise ValueError('SOP 统计参数无效。')
        return JSONResponse(await _database_call(statistics, request.app.state.gateway.store,
            q.get('groupId', ''), q.get('project', ''), items=request.url.path.endswith('/items'), by_sop=by_sop == 'true',
            sop_id=q.get('sopId', ''), category=q.get('category', ''), developer=q.get('developer', ''),
            start_date=q.get('startDate'), end_date=q.get('endDate'),
            before=int(q['before']) if 'before' in q else None,
            page=int(q['page']) if 'page' in q else None, limit=int(q.get('pageSize', '50'))))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_account_options(request):
    from workflow_gateway import _database_call, _internal_error_response
    from jira_options import options
    try:
        refresh = request.query_params.get('refresh', 'false')
        if refresh not in ('true', 'false'):
            raise ValueError('刷新参数无效。')
        return JSONResponse(await _database_call(options, request.app.state.gateway.store,
            request.path_params['account_id'], request.query_params.get('project', ''),
            request.query_params.get('issueType', ''), refresh == 'true'))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)


async def jira_collection_status(request):
    from workflow_gateway import _database_call, _internal_error_response
    from jira_collection_status import collection_status
    try:
        return JSONResponse(await _database_call(collection_status,
            request.app.state.gateway.store, request.path_params['account_id']))
    except (ValueError, RuntimeError) as error:
        return _internal_error_response(error)
