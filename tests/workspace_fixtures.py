from runner.v2.legacy_workspaces import LEGACY_CREATIVE_WORKSPACE_ID, LEGACY_ROUTING_PATH


def write_legacy_routing(root):
    """生成旧版路由迁移夹具。"""
    file = root / LEGACY_ROUTING_PATH
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("""accounts: {work: pm, personal: {creative}}
workspaces:
  pm: {directory: Primary-Project}
  {creative}: {directory: Creative-Project}
  other: {directory: Secondary-Project}
  core: {directory: .}
""".replace('{creative}', LEGACY_CREATIVE_WORKSPACE_ID), encoding='utf-8')
