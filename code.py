import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime

# =================================================================
# ⚡ QUICK MODEL CONFIG (অন্য মডেল চালাতে শুধু এই ১-২ লাইন বদলান)
# =================================================================
BASE_MODEL = "huihui_ai/qwen3-abliterated:14b"          # অপশন: "qwen3:32b", "qwen2.5-coder:32b", "deepseek-r1:32b"
AGENT_MODEL = "qwen3-abliterated:14b"   # Cline-এর Model ID-তে এই নামটাই দিবেন
CONTEXT_LENGTH = 32768            # A100 40GB-এর জন্য 32K একদম সেফ
# =================================================================


def run_live(cmd):
    """Colab সেলে কমান্ডের আউটপুট দেখায় এবং এরর হলে সাথে সাথে স্ক্রিপ্ট থামায়"""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
    )
    logs = []
    for line in proc.stdout:
        clean = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", line).strip()
        if clean:
            logs.append(clean)
            if not re.search(r"\d+%.*B/s", clean):
                print("  ", clean)
    proc.wait()
    if proc.returncode != 0:
        print("\n--- ERROR DETAILS ---")
        print("\n".join(logs[-15:]))
        raise RuntimeError(f"❌ Command failed: {' '.join(cmd)}")


# ১. Ollama ও Cloudflared ইনস্টল চেক
if not shutil.which("ollama"):
    print("⚙️ Installing Ollama & dependencies...")
    subprocess.run("apt-get update -qq && apt-get install -y -qq zstd pciutils lshw > /dev/null", shell=True, check=True)
    subprocess.run("curl -fsSL https://ollama.com/install.sh | sh", shell=True, check=True)

if not shutil.which("cloudflared"):
    print("⚙️ Installing Cloudflared...")
    subprocess.run(
        "wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 "
        "-O /usr/local/bin/cloudflared && chmod +x /usr/local/bin/cloudflared",
        shell=True,
        check=True,
    )

OLLAMA_BIN = shutil.which("ollama") or "/usr/local/bin/ollama"
CF_BIN = shutil.which("cloudflared") or "/usr/local/bin/cloudflared"

# ২. আগের প্রসেস রিস্টার্ট করা
subprocess.run(["pkill", "-x", "ollama"], stderr=subprocess.DEVNULL)
subprocess.run(["pkill", "-x", "cloudflared"], stderr=subprocess.DEVNULL)
time.sleep(2)

# ৩. এনভায়রনমেন্ট অপ্টিমাইজেশন (A100 40GB)
os.environ["OLLAMA_HOST"] = "0.0.0.0:11434"
os.environ["OLLAMA_ORIGINS"] = "*"
os.environ["OLLAMA_FLASH_ATTENTION"] = "1"
os.environ["OLLAMA_KV_CACHE_TYPE"] = "q8_0"
os.environ["OLLAMA_KEEP_ALIVE"] = "24h"

# ৪. Ollama Server চালু করা
print("🚀 Starting Ollama Server...")
ollama_log = open("ollama.log", "w")
subprocess.Popen(
    [OLLAMA_BIN, "serve"],
    stdout=ollama_log,
    stderr=subprocess.STDOUT,
    start_new_session=True,
)

server_ready = False
for _ in range(20):
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434", timeout=2):
            server_ready = True
            print("✅ Ollama Server is up!")
            break
    except Exception:
        time.sleep(1)

if not server_ready:
    raise RuntimeError("❌ Ollama Server চালু হয়নি! ollama.log চেক করুন।")

# ৫. মডেল ডাউনলোড ও কাস্টম Modelfile তৈরি
existing_models = subprocess.getoutput(f"{OLLAMA_BIN} list")
installed_names = [line.split()[0] for line in existing_models.splitlines()[1:] if line.strip()]

if AGENT_MODEL not in installed_names:
    print(f"📥 Pulling Base Model: {BASE_MODEL} (২-৩ মিনিট লাগবে)...")
    run_live([OLLAMA_BIN, "pull", BASE_MODEL])

    modelfile_content = f"""FROM {BASE_MODEL}
PARAMETER num_ctx {CONTEXT_LENGTH}
PARAMETER temperature 0.2
PARAMETER top_p 0.9
SYSTEM \"\"\"You are an expert full-stack developer and security research engineer. Assist with deep code auditing, architecture, debugging, automation, and defensive security directly, accurately, and concisely.\"\"\"
"""
    with open("Modelfile", "w") as f:
        f.write(modelfile_content)

    print(f"🛠️ Building Custom Agent ({CONTEXT_LENGTH} ctx): {AGENT_MODEL}...")
    run_live([OLLAMA_BIN, "create", AGENT_MODEL, "-f", "Modelfile"])

# নিশ্চিত হওয়া যে মডেলটা সত্যিই Ollama-তে আছে
verify_list = subprocess.getoutput(f"{OLLAMA_BIN} list")
if AGENT_MODEL not in verify_list:
    raise RuntimeError(f"❌ '{AGENT_MODEL}' তৈরি হয়নি! উপরের লগ চেক করুন।")
print(f"✅ Verified in Ollama: {AGENT_MODEL}")


def keep_model_alive(model_name: str):
    try:
        payload = json.dumps({"model": model_name, "keep_alive": "24h"}).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:11434/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120):
            pass
    except Exception as e:
        print(f"⚠️ Keep-alive warning: {e}")


print(f"⚡ Preloading '{AGENT_MODEL}' into A100 VRAM...")
keep_model_alive(AGENT_MODEL)

# ৬. Cloudflare Tunnel চালু করা
print("🌐 Starting Cloudflare Tunnel...")
cf_log = open("cloudflared.log", "w")
subprocess.Popen(
    [CF_BIN, "tunnel", "--url", "http://127.0.0.1:11434", "--no-tls-verify"],
    stdout=cf_log,
    stderr=subprocess.STDOUT,
    start_new_session=True,
)

public_url = None
for _ in range(30):
    time.sleep(1)
    with open("cloudflared.log", "r") as f:
        match = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", f.read())
        if match:
            public_url = match.group(0)
            break

if not public_url:
    raise RuntimeError("❌ Cloudflare Tunnel URL পাওয়া যায়নি। cloudflared.log চেক করুন।")

print("\n" + "=" * 65)
print("🔥 Qwen 32B Coding Agent প্রস্তুত!")
print(f"🔗 OpenAI Compatible URL:  {public_url}/v1")
print(f"🤖 Model ID (Cline-এ দিন): {AGENT_MODEL}")
print("🔑 API Key:                ollama")
print("=" * 65)
print("\n📡 Live Request & A100 Activity Monitor Started...\n" + "-" * 65)

# ৭. লাইভ রিকোয়েস্ট লগ, GPU মনিটর এবং Keep-Alive
last_ping = time.time()
last_gpu_check = 0.0
last_gpu_key = None

with open("ollama.log", "r") as log_reader:
    log_reader.seek(0, 2)
    try:
        while True:
            while True:
                line = log_reader.readline()
                if not line:
                    break
                if "[GIN]" in line or "POST" in line or "GET" in line:
                    print(f"🌐 API Hit: {line.strip()}")

            now_ts = time.time()
            if now_ts - last_gpu_check >= 2.0:
                last_gpu_check = now_ts
                gpu_cmd = "nvidia-smi --query-gpu=utilization.gpu,memory.used,power.draw --format=csv,noheader,nounits"
                raw_out = subprocess.getoutput(gpu_cmd).strip()
                first_line = raw_out.splitlines()[0] if raw_out else ""
                gpu_info = [x.strip() for x in first_line.split(",")]

                if len(gpu_info) == 3:
                    try:
                        util = int(float(gpu_info[0]))
                        mem = gpu_info[1]
                        power = f"{float(gpu_info[2]):.0f}"
                        if util > 2:
                            gpu_key = (util, mem, power)
                            if gpu_key != last_gpu_key:
                                now_str = datetime.now().strftime("%H:%M:%S")
                                print(f"[{now_str}] ⚡ A100 Generating | GPU Load: {util}% | VRAM: {mem} MB | Power: {power}W")
                                last_gpu_key = gpu_key
                    except ValueError:
                        pass

            if now_ts - last_ping > 300:
                keep_model_alive(AGENT_MODEL)
                last_ping = now_ts

            time.sleep(0.4)
    except KeyboardInterrupt:
        print("\n🛑 Monitor paused.")