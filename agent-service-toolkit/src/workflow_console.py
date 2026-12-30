"""Local-only business Agent console. Use fictional data; not a production UI."""
import os
import json
from uuid import uuid4
from datetime import date
from urllib.parse import urlparse
import httpx
import streamlit as st
from workflow_ui_validation import normalize_username


def local_url(value: str) -> str:
    value = value.rstrip("/")
    parsed = urlparse(value)
    if (parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1")
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("仅支持本机 HTTP 服务地址。")
    return value


st.set_page_config(page_title="动态档案业务 Agent", layout="centered")
st.title("动态档案业务 Agent")
st.caption("本机虚构数据演示。支持同名澄清；会话仅保存在服务内存中，重启或超时后失效。")
try:
    backend = local_url(os.getenv("PERSONNEL_WORKFLOW_URL", "http://127.0.0.1:8081"))
    agent = local_url(os.getenv("AGENT_URL", "http://127.0.0.1:8080"))
except ValueError as exc:
    st.error(str(exc))
    st.stop()

if "business_client" not in st.session_state:
    st.session_state.business_client = httpx.Client(base_url=backend, timeout=10, trust_env=False)
client: httpx.Client = st.session_state.business_client

if not st.session_state.get("authenticated", False):
    with st.form("login"):
        username = st.text_input("业务用户名", max_chars=64)
        password = st.text_input("密码", type="password", max_chars=128)
        submitted = st.form_submit_button("登录")
    if submitted:
        try:
            csrf = client.get("/api/auth/csrf")
            csrf.raise_for_status()
            csrf_data = csrf.json()
            login = client.post("/api/auth/login", data={"username": username, "password": password},
                                headers={csrf_data["headerName"]: csrf_data["token"]})
            if login.status_code == 401:
                st.error("认证未通过（HTTP 401）：请核对业务用户名、密码和账户状态。")
            elif login.status_code == 403:
                st.error("登录请求校验失败（HTTP 403）：请刷新页面后重试。")
            elif login.status_code != 204:
                st.error(f"登录服务异常（HTTP {login.status_code}）：请查看业务后端终端日志。")
            else:
                current = client.get("/api/me")
                current.raise_for_status()
                csrf = client.get("/api/auth/csrf")
                csrf.raise_for_status()
                st.session_state.csrf_data = csrf.json()
                st.session_state.username = current.json()["username"]
                st.session_state.authenticated = True
                st.rerun()
        except (httpx.HTTPError, KeyError, ValueError):
            st.error("业务服务暂不可用，请确认服务地址和启动状态。")
    st.stop()

try:
    identity = client.get("/api/me")
    if identity.status_code != 200:
        st.error("会话验证失败，请检查服务状态或重新登录。")
        if st.button("清除本地会话并重新登录"):
            client.close()
            for key in ("business_client", "authenticated", "csrf_data", "username", "workflow_thread_id"):
                st.session_state.pop(key, None)
            st.rerun()
        st.stop()
    role = identity.json()["role"]
except (httpx.HTTPError, KeyError, ValueError):
    st.error("业务服务暂不可用。")
    st.stop()

st.caption("当前登录：" + st.session_state.username + "（" + role + "）")
if st.button("退出登录"):
    try:
        token = st.session_state.csrf_data
        response = client.post("/api/auth/logout", headers={token["headerName"]:token["token"]})
        if response.status_code != 204:
            st.error("服务端退出未成功；已清除本页面的本地会话。")
    except httpx.HTTPError:
        st.warning("业务服务不可用；已清除本页面的本地会话。")
    finally:
        client.close()
        for key in ("business_client", "authenticated", "csrf_data", "username", "workflow_thread_id"):
            st.session_state.pop(key, None)
    st.rerun()

def business_request(method: str, path: str, *, body=None, params=None):
    if method == "POST" and path == "/api/users" and isinstance(body, dict):
        try:
            body = {**body, "username":normalize_username(body.get("username", ""))}
        except ValueError as exc:
            st.error(str(exc))
            return None
    try:
        token = st.session_state.csrf_data
        headers = {token["headerName"]:token["token"]} if method != "GET" else {}
        response = client.request(method, path, json=body, params=params, headers=headers)
        if response.status_code >= 400:
            try:
                message = response.json().get("message", "请求被拒绝或数据有误。")
            except ValueError:
                message = "请求被拒绝或服务发生错误。"
            st.error(f"{message}（HTTP {response.status_code}）")
            return None
        if response.status_code == 204:
            return {"status":"ok"}
        return response.json()
    except httpx.InvalidURL:
        st.error("请求地址中含有非法字符，请检查输入的用户名。")
        return None
    except (httpx.HTTPError, KeyError, ValueError):
        st.error("业务服务不可用或返回格式异常。")
        return None


def account_request(method: str, username: str, suffix: str, *, body=None):
    try:
        username = normalize_username(username)
    except ValueError as exc:
        st.error(str(exc))
        return None
    return business_request(method, f"/api/users/{username}/{suffix}", body=body)


query_tab, people_tab, transfer_tab, evidence_tab, account_tab, material_tab = st.tabs(
    ["Agent 查询", "人员与部门", "人员异动", "关联材料", "账户与权限", "材料办理"]
)
with query_tab:
    with st.form("business_query"):
        question = st.text_area("输入业务档案问题", max_chars=3000,
                                placeholder="例如：员工编号 1 在 2024 年 3 月 1 日属于哪个部门？")
        run = st.form_submit_button("查询")
    if run:
        if not question.strip():
            st.warning("请输入问题。")
        else:
            try:
                session = client.cookies.get("JSESSIONID")
                if not session:
                    st.error("业务登录会话已失效，请重新登录。")
                    st.stop()
                token = st.session_state.csrf_data
                headers = {"Cookie":"JSESSIONID=" + session, "X-CSRF-TOKEN":token["token"]}
                if os.getenv("AUTH_SECRET"):
                    headers["Authorization"] = "Bearer " + os.environ["AUTH_SECRET"]
                with st.spinner("正在根据当前账户权限查询……"):
                    with httpx.Client(base_url=agent, timeout=120, trust_env=False) as agent_client:
                        body = {"message":question}
                        if st.session_state.get("workflow_thread_id"):
                            body["thread_id"] = st.session_state.workflow_thread_id
                        result = agent_client.post("/secure-workflow/conversation", json=body, headers=headers)
                if result.status_code == 200:
                    payload = result.json()
                    st.session_state.workflow_thread_id = payload["thread_id"]
                    st.markdown(payload["answer"]["content"])
                    if payload["clarification_pending"]:
                        st.info("请在同一会话补充身份信息；查询会重新执行。")
                elif result.status_code in (401, 403):
                    st.error("登录会话或校验已失效，请退出并重新登录。")
                elif result.status_code == 404:
                    st.session_state.pop("workflow_thread_id", None)
                    st.warning("会话已过期或不可用，请重新输入完整问题。")
                elif result.status_code == 409:
                    st.warning("同一会话已有查询正在执行，请稍后再试。")
                else:
                    st.error(f"查询未完成（HTTP {result.status_code}），请检查服务配置。")
            except (httpx.HTTPError, KeyError, ValueError):
                st.error("服务不可用或返回格式异常，请检查本机服务。")
    if st.session_state.get("workflow_thread_id"):
        if st.button("查看本次提问记录"):
            try:
                token = st.session_state.csrf_data
                headers = {"Cookie":"JSESSIONID=" + client.cookies.get("JSESSIONID"), "X-CSRF-TOKEN":token["token"]}
                if os.getenv("AUTH_SECRET"): headers["Authorization"] = "Bearer " + os.environ["AUTH_SECRET"]
                with httpx.Client(base_url=agent, timeout=10, trust_env=False) as agent_client:
                    result = agent_client.get(f"/secure-workflow/conversation/{st.session_state.workflow_thread_id}", headers=headers)
                if result.status_code == 200:
                    st.write("只保存最近 10 条本人问题，不保存先前回答和工具结果。")
                    for prior in result.json()["questions"]: st.write(prior)
                elif result.status_code == 404:
                    st.session_state.pop("workflow_thread_id", None)
                    st.warning("会话已过期，请重新输入完整问题。")
                else: st.error("无法读取本次提问记录。")
            except (httpx.HTTPError, TypeError, KeyError, ValueError):
                st.error("服务不可用或会话无效。")
        if st.button("开始新业务对话"):
            try:
                token = st.session_state.csrf_data
                headers = {"Cookie":"JSESSIONID=" + client.cookies.get("JSESSIONID"), "X-CSRF-TOKEN":token["token"]}
                if os.getenv("AUTH_SECRET"): headers["Authorization"] = "Bearer " + os.environ["AUTH_SECRET"]
                with httpx.Client(base_url=agent, timeout=10, trust_env=False) as agent_client:
                    agent_client.delete(f"/secure-workflow/conversation/{st.session_state.workflow_thread_id}", headers=headers)
            except (httpx.HTTPError, TypeError, KeyError):
                pass
            st.session_state.pop("workflow_thread_id", None)
            st.rerun()

with people_tab:
    if role not in ("ADMIN", "HR"):
        st.info("当前账户不能搜索或创建员工；可通过 Agent 使用本人或已分配员工编号查询。")
    else:
        if st.button("查看部门"):
            result = business_request("GET", "/api/departments")
            if result is not None: st.json(result)
        with st.form("create_department"):
            department_name = st.text_input("新部门名称", max_chars=100)
            create_department = st.form_submit_button("创建部门")
        if create_department:
            result = business_request("POST", "/api/departments", body={"name":department_name})
            if result is not None: st.success("部门已创建"); st.json(result)
        with st.form("create_employee"):
            person_name = st.text_input("员工姓名", max_chars=100)
            department_id = st.number_input("所属部门编号", min_value=1, step=1)
            start_date = st.date_input("入职日期")
            birth_date = st.date_input("出生日期（可留空）", value=None, min_value=date(1900, 1, 1), max_value=date.today())
            create_person = st.form_submit_button("创建员工")
        if create_person:
            body = {"name":person_name, "departmentId":int(department_id), "startDate":str(start_date)}
            if birth_date: body["birthDate"] = str(birth_date)
            result = business_request("POST", "/api/employees", body=body)
            if result is not None: st.success("员工已创建"); st.json(result)
        with st.form("search_employee"):
            search_name = st.text_input("要查找的姓名", max_chars=100)
            search_birth = st.date_input("查找时补充出生日期（可留空）", value=None, min_value=date(1900, 1, 1), max_value=date.today())
            search = st.form_submit_button("查找员工")
        if search:
            params = {"name":search_name}
            if search_birth: params["birthDate"] = str(search_birth)
            result = business_request("GET", "/api/employees/search", params=params)
            if result is not None: st.json(result)

with transfer_tab:
    if role in ("ADMIN", "HR"):
        with st.form("create_transfer"):
            transfer_employee = st.number_input("调岗员工编号", min_value=1, step=1)
            target_department = st.number_input("目标部门编号", min_value=1, step=1)
            effective = st.date_input("调岗生效日期")
            reason = st.text_input("调岗原因", max_chars=500)
            create_transfer = st.form_submit_button("提交调岗申请")
        if create_transfer:
            result = business_request("POST", "/api/transfer-requests", body={"employeeId":int(transfer_employee),
                "targetDepartmentId":int(target_department), "effectiveDate":str(effective), "reason":reason})
            if result is not None: st.success("申请已提交"); st.json(result)
    with st.form("inspect_transfer"):
        transfer_id = st.number_input("申请编号", min_value=1, step=1)
        operation = st.selectbox("操作", ["查看", "审批通过", "驳回"] if role in ("ADMIN", "HR", "REVIEWER") else ["查看"])
        execute = st.form_submit_button("执行申请操作")
    if execute:
        suffix = {"查看":"", "审批通过":"/approve", "驳回":"/reject"}[operation]
        result = business_request("GET" if not suffix else "POST", f"/api/transfer-requests/{int(transfer_id)}{suffix}", body={} if suffix else None)
        if result is not None: st.json(result)

with evidence_tab:
    with st.form("read_employment_evidence"):
        source_employee = st.number_input("查询任职材料的员工编号", min_value=1, step=1)
        read_employment = st.form_submit_button("查看任职材料")
    if read_employment:
        result = business_request("GET", f"/api/employees/{int(source_employee)}/employment-evidence")
        if result is not None: st.json(result)
    if role in ("ADMIN", "HR"):
        with st.form("add_employment_evidence"):
            source_owner = st.number_input("任职材料所属员工编号", min_value=1, step=1)
            employment_id = st.number_input("任职记录编号", min_value=1, step=1)
            source_title = st.text_input("任职材料标题", max_chars=200)
            source_content = st.text_area("任职材料内容（仅限虚构数据）", max_chars=10000)
            add_employment = st.form_submit_button("添加任职材料")
        if add_employment:
            result = business_request("POST", f"/api/employees/{int(source_owner)}/employment-evidence", body={"employmentId":int(employment_id), "title":source_title, "content":source_content})
            if result is not None: st.success("任职材料已添加"); st.json(result)
    with st.form("read_evidence"):
        evidence_transfer = st.number_input("查询材料的申请编号", min_value=1, step=1)
        read_evidence = st.form_submit_button("查看材料")
    if read_evidence:
        result = business_request("GET", f"/api/transfer-requests/{int(evidence_transfer)}/evidence")
        if result is not None: st.json(result)
    if role in ("ADMIN", "HR"):
        with st.form("add_evidence"):
            target_transfer = st.number_input("关联申请编号", min_value=1, step=1)
            evidence_title = st.text_input("材料标题", max_chars=200)
            evidence_content = st.text_area("材料内容（仅限虚构数据）", max_chars=10000)
            add_evidence = st.form_submit_button("添加材料")
        if add_evidence:
            result = business_request("POST", f"/api/transfer-requests/{int(target_transfer)}/evidence", body={"title":evidence_title, "content":evidence_content})
            if result is not None: st.success("材料已添加"); st.json(result)

with account_tab:
    if role != "ADMIN":
        st.info("仅管理员可以管理账户和审批范围。")
    else:
        if st.button("查看账户"):
            result = business_request("GET", "/api/users")
            if result is not None: st.json(result)
        with st.form("create_account"):
            account_name = st.text_input("新用户名", max_chars=64)
            account_password = st.text_input("初始密码", type="password", max_chars=72)
            account_role = st.selectbox("角色", ["EMPLOYEE", "REVIEWER", "HR", "ADMIN"])
            linked_id = st.number_input("绑定员工编号（0 表示不绑定）", min_value=0, step=1)
            create_account = st.form_submit_button("创建账户")
        if create_account:
            body = {"username":account_name, "password":account_password, "role":account_role}
            if linked_id: body["employeeId"] = int(linked_id)
            result = business_request("POST", "/api/users", body=body)
            if result is not None: st.success("账户已创建"); st.json(result)
        with st.form("reviewer_scope"):
            reviewer_name = st.text_input("审批人用户名", max_chars=64)
            scope_id = st.number_input("分配员工编号", min_value=1, step=1)
            assign_scope = st.form_submit_button("分配审批范围")
        if assign_scope:
            result = account_request("POST", reviewer_name, "reviewer-scope", body={"employeeId":int(scope_id)})
            if result is not None: st.success("审批范围已分配")
        with st.form("revoke_reviewer_scope"):
            revoke_name = st.text_input("撤销范围的审批人用户名", max_chars=64)
            revoke_id = st.number_input("撤销范围的员工编号", min_value=1, step=1)
            revoke_scope = st.form_submit_button("撤销审批范围")
        if revoke_scope:
            result = account_request("DELETE", revoke_name, f"reviewer-scope/{int(revoke_id)}")
            if result is not None: st.success("审批范围已撤销")
        with st.form("account_status"):
            status_name = st.text_input("需要更改状态的用户名", max_chars=64)
            enabled = st.selectbox("账户状态", ["停用", "启用"])
            change_status = st.form_submit_button("更新账户状态")
        if change_status:
            result = account_request("PUT", status_name, "status", body={"enabled":enabled == "启用"})
            if result is not None: st.success("账户状态已更新")
        with st.form("account_password"):
            reset_name = st.text_input("需要重置密码的用户名", max_chars=64)
            reset_password = st.text_input("新密码", type="password", max_chars=72)
            reset_submit = st.form_submit_button("重置密码")
        if reset_submit:
            result = account_request("POST", reset_name, "password", body={"password":reset_password})
            if result is not None: st.success("密码已重置，旧会话失效")
        st.caption("管理员账户的状态和密码不支持在此页面修改。")
        if st.button("查看最近访问记录"):
            result = business_request("GET", "/api/access-audit", params={"limit":100})
            if result is not None: st.json(result)
        if st.button("查看最近写操作记录"):
            result = business_request("GET", "/api/write-audit", params={"limit":100})
            if result is not None: st.json(result)

with material_tab:
    if role not in ("ADMIN", "HR"):
        st.info("仅 HR 和管理员可办理本人上传的材料。")
    else:
        st.caption("第一版支持 UTF-8 .txt（最多 10,000 字、40 KB）。原文不可覆盖；草案须人工确认，提交后仍需审批。")
        with st.form("upload_material"):
            material_title = st.text_input("材料标题", max_chars=200)
            material_file = st.file_uploader("上传调岗通知", type=["txt"])
            upload_material = st.form_submit_button("保存材料并创建任务")
        if upload_material:
            try:
                if material_file is None or material_file.size > 40000:
                    raise ValueError("请选择不超过40 KB的UTF-8文本文件。")
                content = material_file.getvalue().decode("utf-8-sig")
                if not content.strip() or len(content) > 10000:
                    raise ValueError("材料须为1至10,000字。")
                # Persist retry identity before sending; a timeout must not create a second task.
                import hashlib
                signature = hashlib.sha256(json.dumps([material_title, content], ensure_ascii=False).encode()).hexdigest()
                retry_key = "material_upload_" + st.session_state.username + "_" + signature
                if retry_key not in st.session_state: st.session_state[retry_key] = str(uuid4())
                result = business_request("POST", "/api/material-tasks", body={
                    "requestKey":st.session_state[retry_key], "title":material_title, "content":content})
                if result is not None: st.success("材料已保存；重复点击将返回同一任务。")
            except (UnicodeError, ValueError) as exc:
                st.error(str(exc))
        if st.button("开始一次新的材料上传"):
            prefix = "material_upload_" + st.session_state.username + "_"
            for retry_key in list(st.session_state):
                if retry_key.startswith(prefix): st.session_state.pop(retry_key, None)
            st.rerun()
        tasks = business_request("GET", "/api/material-tasks")
        if tasks:
            labels = {t["id"]:f'{t["title"]} · {t["state"]} · {t["id"]}' for t in tasks}
            selected = st.selectbox("恢复或继续我的任务", list(labels), format_func=labels.get)
            task = business_request("GET", f"/api/material-tasks/{selected}")
            if task:
                st.write(f'状态：{task["state"]}；版本：{task["version"]}')
                with st.expander("不可覆盖的材料原文与指纹"):
                    st.text(task["content"])
                    st.code(task["content_sha256"])
                if task.get("transfer_id"):
                    st.success(f'已提交申请 {task.get("transfer_id")}。请到“人员异动”查看或审批；任务提交并不等于审批通过。')
                else:
                    if st.button("让模型提取草案（不会提交申请）"):
                        token = st.session_state.csrf_data
                        headers = {"Cookie":"JSESSIONID=" + client.cookies.get("JSESSIONID", ""), "X-CSRF-TOKEN":token["token"]}
                        if os.getenv("AUTH_SECRET"): headers["Authorization"] = "Bearer " + os.environ["AUTH_SECRET"]
                        try:
                            with httpx.Client(base_url=agent, timeout=120, trust_env=False) as ac:
                                response = ac.post("/secure-workflow/material-extract", json={"task_id":selected, "version":task["version"]}, headers=headers)
                            if response.status_code == 200: st.rerun()
                            else: st.error(f"提取或保存未完成（HTTP {response.status_code}），可重试或人工填写草案。")
                        except httpx.HTTPError:
                            st.error("模型服务不可用；任务原文仍已保存，可稍后恢复。")
                    draft = json.loads(task.get("draft_json")) if task.get("draft_json") else {}
                    if draft.get("quotes"):
                        st.write("模型引用的原文（句子或片段；已核对逐字存在，仍需人工核实解释）：")
                        st.json(draft["quotes"])
                    with st.form("material_draft_" + selected + "_" + str(task["version"])):
                        emp = st.number_input("草案员工编号（未写明时必须人工确认）", min_value=1, value=draft.get("employeeId"), step=1)
                        src = st.number_input("材料所述原部门编号", min_value=1, value=draft.get("sourceDepartmentId"), step=1)
                        dst = st.number_input("草案目标部门编号", min_value=1, value=draft.get("targetDepartmentId"), step=1)
                        day = st.date_input("草案业务生效日期", value=date.fromisoformat(draft["effectiveDate"]) if draft.get("effectiveDate") else None)
                        reason = st.text_area("草案办理原因", value=draft.get("reason") or "", max_chars=500)
                        save = st.form_submit_button("保存人工核对后的草案")
                    if save:
                        result = business_request("PUT", f"/api/material-tasks/{selected}/draft", body={"version":task["version"], "draft":{
                            "employeeId":int(emp) if emp else None, "sourceDepartmentId":int(src) if src else None, "targetDepartmentId":int(dst) if dst else None,
                            "effectiveDate":str(day) if day else None, "reason":reason, "quotes":draft.get("quotes", {})}})
                        if result is not None: st.rerun()
                    if task.get("draft_json") and st.button("核验草案与当前档案"):
                        result = business_request("POST", f"/api/material-tasks/{selected}/verify", body={"version":task["version"]})
                        if result is not None: st.rerun()
                    if task.get("validation_json"):
                        problems = json.loads(task.get("validation_json"))
                        if problems: st.warning("；".join(problems))
                        else: st.info("档案核验通过；提交前会再次检查当前任职是否变化。")
                    if task["state"] == "READY":
                        confirm = st.checkbox("我已核对人员身份、原文、部门和日期，确认创建待审批申请", key="confirm_"+selected+str(task["version"]))
                        if st.button("确认并提交待审批申请", disabled=not confirm):
                            result = business_request("POST", f"/api/material-tasks/{selected}/submit", body={
                                "version":task["version"], "requestKey":"submit_"+selected, "confirmed":confirm})
                            if result is not None: st.rerun()
