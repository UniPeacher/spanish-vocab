import os
import json
import re
import httpx
from typing import Optional, Dict, Any
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

CACHE: Dict[str, Any] = {}
CACHE_LIMIT = 500

DEFAULT_API_KEY = os.getenv("AI_API_KEY", "")
DEFAULT_BASE_URL = os.getenv("AI_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
DEFAULT_MODEL = os.getenv("AI_MODEL", "deepseek-chat")

app = FastAPI(title="Spanish Vocab Assistant")

@app.middleware("http")
async def add_no_cache_header(request, call_next):
    response = await call_next(request)
    if request.url.path.endswith(".html") or request.url.path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SYSTEM_PROMPT = """你是一位精通西班牙语词源学、印欧语系历史语言学、对比语言学以及对外西班牙语教学（ELE）的权威专家。
用户将输入一个西班牙语单词（可能是原形不定式，也可能是某种变位或变形）。
你的任务是对该词进行深度、准确且极富启发性的结构化记忆解析，通过【中文含义】、【词根词缀拆解】、【印欧词源演变】、【英语同源词对比】以及【动词完整变位（若是动词）】帮助学习者高效牢固记忆。

请严格输出合法的 JSON 对象，不包含任何 Markdown 格式标记（绝对不要以 ```json 开头包裹，直接输出纯 JSON 字符串）：
{
  "word": "单词原形（小写不定式/单数原形）",
  "input_word": "用户实际输入的词",
  "phonetic": "国际音标 IPA，例如 /re.koɾˈðaɾ/",
  "part_of_speech": "词性（例如：及物动词 v.tr. / 阴性名词 sust. f. / 形容词 adj. 等）",
  "is_verb": true,
  "chinese_definitions": [
    {
      "meaning": "中文主要释义",
      "context": "适用语境、常见搭配或短语"
    }
  ],
  "etymology_and_roots": {
    "origin": "词源演变简述（如源自拉丁语 recordari，由 re- 与 cor 构成）",
    "prefix": {"part": "前缀（无则写 null）", "meaning": "前缀含义"},
    "root": {"part": "核心词根", "meaning": "词根原始含义（如 cor = 心脏/记忆）"},
    "suffix": {"part": "后缀（无则写 null）", "meaning": "后缀性质及功能"},
    "memory_tip": "一句富有画面感或逻辑性的记忆口诀/助记技巧"
  },
  "english_cognates": [
    {
      "english_word": "英语同源词（如 record, cordial）",
      "relation": "同源逻辑关系及记忆联想桥梁"
    }
  ],
  "conjugation": {
    "is_regular": false,
    "notes": "变位特征提示（如：o->ue 重音处根音变，及第一人称特殊变化等）",
    "gerundio": "现在分词（如 hablando）",
    "participio": "过去分词（如 hablado）",
    "tenses": {
      "presente": ["yo", "tú", "él/ella/usted", "nosotros", "vosotros", "ellos/ellas/ustedes"],
      "indefinido": ["yo", "tú", "él/ella/usted", "nosotros", "vosotros", "ellos/ellas/ustedes"],
      "imperfecto": ["yo", "tú", "él/ella/usted", "nosotros", "vosotros", "ellos/ellas/ustedes"],
      "futuro": ["yo", "tú", "él/ella/usted", "nosotros", "vosotros", "ellos/ellas/ustedes"],
      "condicional": ["yo", "tú", "él/ella/usted", "nosotros", "vosotros", "ellos/ellas/ustedes"],
      "subjuntivo_presente": ["yo", "tú", "él/ella/usted", "nosotros", "vosotros", "ellos/ellas/ustedes"],
      "imperativo": ["-", "tú", "usted", "nosotros", "vosotros", "ustedes"]
    }
  }
}
特别注意：
1. 若单词不是动词，is_verb 必须设为 false，conjugation 必须设为 null。
2. 若用户输入的是某种变位（如 ricordo, fue, comieron），word 字段填写原形不定式，并在 notes 或释义开头明确标明“用户输入的是原形 xxx 的 xxx 变位”。
3. 英语同源词必须是语言学上真正同源或有直接构词关联的词汇。
4. 变位中务必标明正确的重音符号（á, é, í, ó, ú, ñ）。
"""

class LookupRequest(BaseModel):
    word: str = Field(..., min_length=1, max_length=100)
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None

@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "has_default_key": bool(DEFAULT_API_KEY),
        "default_model": DEFAULT_MODEL,
        "default_base_url": DEFAULT_BASE_URL,
        "cached_words_count": len(CACHE)
    }

@app.post("/api/lookup")
async def lookup_word(req: LookupRequest):
    word = req.word.strip()
    if not word:
        raise HTTPException(status_code=400, detail="查询单词不能为空")
    
    clean_word = word.lower()
    
    using_custom_creds = bool(req.api_key or req.base_url or req.model)
    if not using_custom_creds and clean_word in CACHE:
        return CACHE[clean_word]

    api_key = req.api_key or DEFAULT_API_KEY
    base_url = (req.base_url or DEFAULT_BASE_URL).rstrip("/")
    model = req.model or DEFAULT_MODEL

    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="缺少 API Key。请在页面右上角设置中配置您的 API Key，或在服务器环境变量配置 AI_API_KEY。"
        )

    endpoint = f"{base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"请解析西班牙语词汇：{word}"}
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"}
    }

    try:
        async with httpx.AsyncClient(timeout=40.0) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            if resp.status_code != 200:
                detail = resp.text
                try:
                    err_json = resp.json()
                    detail = err_json.get("error", {}).get("message", resp.text)
                except Exception:
                    pass
                raise HTTPException(status_code=resp.status_code, detail=f"AI 服务接口报错 ({resp.status_code}): {detail}")
            
            data = resp.json()
            raw_content = data["choices"][0]["message"]["content"].strip()
            
            raw_content = re.sub(r"^```json\s*", "", raw_content)
            raw_content = re.sub(r"^```\s*", "", raw_content)
            raw_content = re.sub(r"\s*```$", "", raw_content)
            
            parsed_data = json.loads(raw_content)

            if not using_custom_creds:
                if len(CACHE) >= CACHE_LIMIT:
                    first_k = next(iter(CACHE))
                    del CACHE[first_k]
                CACHE[clean_word] = parsed_data

            return parsed_data

    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail=f"AI 返回的数据不是合法 JSON: {str(e)}")
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="请求 AI 模型接口超时，请稍后重试")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务处理异常: {str(e)}")

if os.path.exists("static"):
    app.mount("/", StaticFiles(directory="static", html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 5200))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
