from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
import subprocess
import os
import shutil
import tempfile
import requests
import traceback

app = FastAPI()

GROQ_API_KEY = os.environ.get("GROQ_API_KEY")

class RepoRequest(BaseModel):
    github_url: str

def scan_repo(repo_path):
    file_tree = []
    important_files = {}
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in ['.git', 'node_modules', '__pycache__', '.env']]
        for file in files:
            filepath = os.path.join(root, file)
            relative = os.path.relpath(filepath, repo_path)
            file_tree.append(relative)
            if file in ['package.json', 'requirements.txt', 'pom.xml', 'go.mod', 'Gemfile', 'app.py', 'main.py', 'server.js', 'manage.py']:
                try:
                    with open(filepath, 'r', errors='ignore') as f:
                        important_files[relative] = f.read()[:2000]
                except:
                    pass
    return file_tree, important_files

def generate_dockerfile(file_tree, important_files, error=None):
    tree_str = "\n".join(file_tree[:50])
    files_str = "\n\n".join([f"=== {k} ===\n{v}" for k, v in important_files.items()])
    error_context = f"\n\nPrevious Dockerfile failed with this error:\n{error}\nPlease fix it." if error else ""
    prompt = f"""Analyze this repository and generate a working Dockerfile.

File structure:
{tree_str}

Key files:
{files_str}
{error_context}

Return ONLY the Dockerfile content, no explanation, no markdown, no backticks."""
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json"
        },
        json={
            "model": "llama-3.3-70b-versatile",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1024
        }
    )
    result = response.json()
    if "choices" not in result:
        raise Exception(f"Groq error: {result}")
    return result["choices"][0]["message"]["content"].strip()

@app.post("/analyze")
async def analyze_repo(request: RepoRequest):
    tmp_dir = tempfile.mkdtemp()
    try:
        clone_result = subprocess.run(
            f'git clone {request.github_url} "{tmp_dir}"',
            capture_output=True, text=True, timeout=120, shell=True,
            encoding='utf-8', errors='replace'
        )
        if clone_result.returncode != 0:
            return JSONResponse(status_code=400, content={"error": f"Failed to clone: {clone_result.stderr}", "attempts": [], "success": False, "final_dockerfile": "", "file_tree": []})

        file_tree, important_files = scan_repo(tmp_dir)
        dockerfile_content = None
        build_output = ""
        success = False
        attempts = []

        for attempt in range(3):
            dockerfile_content = generate_dockerfile(file_tree, important_files, error=build_output if attempt > 0 else None)
            dockerfile_path = os.path.join(tmp_dir, "Dockerfile")
            with open(dockerfile_path, "w") as f:
                f.write(dockerfile_content)

            image_tag = f"dockerforge-test-{attempt}"
            build_result = subprocess.run(
                f'docker build -t {image_tag} "{tmp_dir}"',
                capture_output=True, text=True, timeout=300, shell=True,
                encoding='utf-8', errors='replace'
            )
            build_output = (build_result.stdout or "") + (build_result.stderr or "")

            container_started = False
            run_output = ""

            if build_result.returncode == 0:
                success = True
                run_result = subprocess.run(
                    f'docker run -d --name {image_tag}-container {image_tag}',
                    capture_output=True, text=True, timeout=30, shell=True,
                    encoding='utf-8', errors='replace'
                )
                run_output = (run_result.stdout or "") + (run_result.stderr or "")
                container_started = run_result.returncode == 0
                subprocess.run(f"docker stop {image_tag}-container", capture_output=True, shell=True)
                subprocess.run(f"docker rm {image_tag}-container", capture_output=True, shell=True)
                subprocess.run(f"docker rmi {image_tag}", capture_output=True, shell=True)

            attempts.append({
                "attempt": attempt + 1,
                "dockerfile": dockerfile_content,
                "output": build_output,
                "success": build_result.returncode == 0,
                "run_output": run_output,
                "container_started": container_started
            })

            if success:
                break

        return JSONResponse(content={
            "success": success,
            "attempts": attempts,
            "final_dockerfile": dockerfile_content,
            "file_tree": file_tree[:30]
        })
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"error": str(e), "attempts": [], "success": False, "final_dockerfile": str(e), "file_tree": []})
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

@app.get("/", response_class=HTMLResponse)
async def root():
    with open("index.html", encoding="utf-8") as f:
        return f.read()

app.mount("/static", StaticFiles(directory="static"), name="static")