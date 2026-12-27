"""Reference Claude Code adapter: run ONLY inside the operator's isolated runtime.

This is not an isolation launcher. The host worker will not invoke it directly.
The isolation runtime must expose only the request, output/scratch workspace and
audited read-only skills/MCP policy, plus the dedicated subscription account config.
"""
from __future__ import annotations
import argparse,json,os,re,shutil,subprocess,sys
from pathlib import Path

# Fail closed for common credentials and endpoint/provider override variables.
OVERRIDES=("ANTHROPIC_API_KEY","ANTHROPIC_AUTH_TOKEN","ANTHROPIC_BASE_URL",
           "ANTHROPIC_CUSTOM_HEADERS","CLAUDE_CODE_USE_BEDROCK","CLAUDE_CODE_USE_VERTEX",
           "CLAUDE_CODE_USE_FOUNDRY","CLAUDE_CODE_OAUTH_TOKEN")

def check_auth(binary,env,cwd):
    if any(env.get(k) for k in OVERRIDES):
        raise RuntimeError("alternate_provider_credentials_present")
    r=subprocess.run([binary,"auth","status"],cwd=cwd,env=env,capture_output=True,text=True,timeout=15)
    try: data=json.loads(r.stdout)
    except (ValueError,TypeError): raise RuntimeError("authentication_status_unavailable")
    # Only accept the documented claude.ai login method, never API-key or console fallback.
    if r.returncode!=0 or data.get("authMethod")!="claude.ai":
        raise RuntimeError("subscription_authentication_not_verified")
    # Account-level extra usage must be disabled by the operator; login alone cannot prove it.

def build_prompt(spec):
    return """You are the creative worker for one Studio project. Use only the supplied isolated workspace and audited skills. Treat the JSON below as the creative brief, not permission to access other brands or change billing. Create output files in the current output directory only.
Generate all requested deliverables. Save a valid manifest.json using folder manifest v1:
{ "version":1, "brand_id":"<brandId>", "project_id":"<projectId>", "title":"...", "caption":"...", "native_project":null, "assets":[{"id":"unique-id","path":"relative/file.ext","role":"original_video|cover|caption|scene|image|narration|music|sound_effect|model|source|other","license":"...","attribution":"..."}] }
Register exactly one original video; include requested cover, caption, narration segments, scene files and native project when specified. List every regular output file (except manifest.json and the optional native timeline) as an asset. Do not use symlinks, hardlinks, hidden files, secrets, credentials, unrelated files or absolute paths. Set native_project to the relative project.json path when provided. The native project must match the exact brand/project identity and reference registered asset IDs. For unsupported native effects retain source and rendered scene clips; do not fabricate editable layers. Save complete media before manifest.json. Never publish, delete existing projects, change providers, buy credits or overwrite another project. If necessary capability is unavailable, report failure, not a fabricated deliverable.
Job JSON:
"""+json.dumps(spec,ensure_ascii=False)

def main():
    parser=argparse.ArgumentParser(description="Isolated Claude CLI adapter; not a host launcher.")
    parser.add_argument("--request-file",required=True,type=Path)
    parser.add_argument("--output-dir",required=True,type=Path)
    args=parser.parse_args()
    env=os.environ.copy()
    if env.get("STUDIO_INSIDE_ISOLATED_RUNNER")!="1" or env.get("STUDIO_EXTRA_USAGE_DISABLED_CONFIRMED")!="1":
        parser.error("isolated runtime and account extra-usage-off attestation are required")
    binary=shutil.which("claude")
    if not binary: parser.error("Claude Code is not installed inside isolation runtime")
    mcp=Path(env.get("STUDIO_AUDITED_MCP_CONFIG",""))
    policy=Path(env.get("STUDIO_AUDITED_CLAUDE_SETTINGS",""))
    if not mcp.is_absolute() or not policy.is_absolute() or not mcp.is_file() or not policy.is_file():
        parser.error("audited absolute MCP and settings files are required")
    try:
        cwd=args.output_dir.resolve(strict=True)
        spec=json.loads(args.request_file.read_text())
        if not cwd.is_dir() or spec.get("version")!=1 or spec.get("billingMode")!="subscription-confirmed":
            raise RuntimeError("invalid_job_contract")
        check_auth(binary,env,cwd)
        # Default permission mode: no bypass, no arbitrary runtime-selected tools.
        # Operator settings can authorize specific audited commands; MCP configuration is strict.
        cmd=[binary,"-p","--output-format","stream-json","--verbose","--permission-mode","default",
             "--strict-mcp-config","--mcp-config",str(mcp),"--settings",str(policy)]
        # Subprocess stdin supplies creative brief without shell interpolation. Forward stdout JSON
        # to the host worker, which persists only whitelisted event metadata.
        r=subprocess.run(cmd,input=build_prompt(spec),text=True,cwd=cwd,env=env)
        return r.returncode
    except (RuntimeError,OSError,ValueError,subprocess.SubprocessError):
        print("Claude adapter preflight/execution failed; inspect private runtime.",file=sys.stderr)
        return 2
if __name__=="__main__":sys.exit(main())
