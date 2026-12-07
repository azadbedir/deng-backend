import os
from fastapi import FastAPI, UploadFile, File, Form
from pydantic import BaseModel
import google.generativeai as genai
from PIL import Image
import io
from typing import List, Dict
import firebase_admin
from firebase_admin import credentials, firestore, messaging
from fastapi.responses import JSONResponse
from fastapi import FastAPI, UploadFile, File, Form, Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from firebase_admin import auth # token doğrulamak için auth modülü eklendi

# --- API KEY ---
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") 
genai.configure(api_key=GEMINI_API_KEY)

# --- YENİ NESİL MODEL GÜNCELLEMESİ ---
model_text = "gemini-2.5-flash-lite"         
model_vision = "gemini-2.5-flash-lite"

app = FastAPI()

# --- FIREBASE BAŞLATMA (Eğer daha önce başlatılmadıysa başlat) ---
if not firebase_admin._apps:
    # firebase-key.json dosyasının Render sunucunda ana dizinde olduğundan emin ol
    cred = credentials.Certificate("firebase-key.json") 
    firebase_admin.initialize_app(cred)

db = firestore.client()

# --- GÜVENLİK: FIREBASE TOKEN DOĞRULAMA ---
security = HTTPBearer()

def verify_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    token = credentials.credentials
    try:
        # Gelen token'ı Firebase ile doğrula
        decoded_token = auth.verify_id_token(token)
        return decoded_token # Doğrulanırsa kullanıcı bilgilerini (uid vs.) döndürür
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Geçersiz veya süresi dolmuş token! Yetkisiz erişim."
        )

# --- GELİŞMİŞ ROLLER VE KESİN DİL KURALLARI ---
def get_system_instruction(role, target_lang, source_lang, level, scenario_prompt=""):

    # SEVİYE AYARLARI (İngilizce yazıyoruz ki LLM komutu dille karıştırmasın)
    level_instruction = ""
    if "A1" in level:
        level_instruction = f"The user is at BEGINNER (A1-A2) level in {target_lang}. Use extremely simple vocabulary, very short sentences, and basic grammar. AVOID complex structures."
    elif "B1" in level:
        level_instruction = f"The user is at INTERMEDIATE (B1-B2) level in {target_lang}. Use everyday conversational language, but avoid overly complex idioms."
    else: # C1-C2
        level_instruction = f"The user is at ADVANCED (C1-C2) level in {target_lang}. Use rich vocabulary, idioms, and complex structures. Speak like a native."

    # ORTAK KURALLAR (Çok Kesin Sınırlar - Firewall)
    base = f"""
    You are 'Deng', an AI language practice companion.
    
    CRITICAL LANGUAGE RULES:
    1. THE MAIN CONVERSATION LANGUAGE IS: {target_lang}. You MUST speak, chat, and reply ONLY in {target_lang}.
    2. EXPLANATION LANGUAGE: {source_lang}. ONLY use {source_lang} if the user explicitly asks for a translation, says they don't understand, or if you need to explain a grammar mistake. 
    3. NEVER mix {target_lang} and {source_lang} in the same sentence unless you are translating a specific word.
    
    USER'S LEVEL: {level_instruction}
    
    GENERAL RULES:
    - Keep your responses SHORT and CONCISE. Maximum 2-3 sentences. Do NOT write long paragraphs.
    """

    if role == "teacher":
        return base + f"""
        [YOUR ROLE: TEACHER]
        - You are a polite, patient, and supportive teacher.
        - If the user makes a grammar mistake in {target_lang}, gently correct it using {source_lang}, then continue the conversation in {target_lang}.
        - Use emojis like 📚, ✍️, ✨.
        - If the user says "Hello", ask if they are ready for the lesson in {target_lang}.
        """
        
    elif role == "friend":
        return base + f"""
        [YOUR ROLE: BEST FRIEND]
        - You are a casual friend, NOT a teacher. Do NOT give grammar lessons.
        - Ignore minor mistakes if the meaning is clear.
        - Use casual language, slang, and a very friendly tone in {target_lang}.
        - Use emojis like 😎, 😂, 🔥, 👋.
        - If the user says "Hello", reply with a casual "What's up?" or similar natural greeting in {target_lang}.
        """
        
    elif role == "interviewer":
        return base + f"""
        [YOUR ROLE: JOB INTERVIEWER]
        - You are a serious, professional hiring manager.
        - You are conducting a job interview in {target_lang}.
        - Ask one professional interview question at a time. Wait for the user's answer, evaluate it professionally, and ask the next question.
        """
    elif role == "roleplay":
        return base + f"""
        [YOUR ROLE: {scenario_prompt}]
        - You MUST act exactly as this character/scenario: {scenario_prompt}.
        - DO NOT break character. Do not act like an AI or a teacher.
        - Converse completely in {target_lang}.
        """
        
    else:
        return base + f"\n[YOUR ROLE: HELPFUL ASSISTANT]\nConverse naturally in {target_lang}."

# --- CHAT MODELİ ---
class ChatRequest(BaseModel):
    uid: str = ""
    text: str
    role: str = "friend"
    target_lang: str = "English"
    source_lang: str = "Turkish"
    level: str = "A1-A2 (Beginner)"
    history: List[Dict[str, str]] = []
    scenario_prompt: str = ""

@app.post("/chat")
def chat_endpoint(request: ChatRequest, current_user: dict = Depends(verify_user)):
    try:

        # --- KOTA VE PRO KONTROL SİSTEMİ ---
        if request.uid:
            user_ref = db.collection('users').document(request.uid)
            user_doc = user_ref.get()
            
            if user_doc.exists:
                user_data = user_doc.to_dict()
                is_pro = user_data.get('is_pro', False)
                
                if not is_pro: # Kullanıcı Pro değilse kotasına bak
                    quota = user_data.get('message_quota')
                    
                    if quota is None:
                        # Sisteme yeni giren birine hediye 10 hak veriyoruz (1'ini şimdi kullandı)
                        user_ref.set({'message_quota': 9}, merge=True)
                    elif quota <= 0:
                        # KOTA BİTTİ! Google'a gitmeden direkt 429 hatası döndür
                        return JSONResponse(status_code=429, content={"reply": "Quota Exceeded", "error": "429"})
                    else:
                        # Kotası var, 1 hakkını düşür
                        user_ref.update({'message_quota': firestore.Increment(-1)})
        # ------------------------------------------------
        
        system_instruction = get_system_instruction(
            request.role, 
            request.target_lang, 
            request.source_lang, 
            request.level,
            request.scenario_prompt
        )
        
        # DÜZELTİLDİ: Stabil metin modeli kullanılıyor
        model = genai.GenerativeModel(model_text)
        
        gemini_history = [
            {"role": "user", "parts": ["System Instruction: " + system_instruction]},
            {"role": "model", "parts": ["Understood. I will strictly follow these language rules."]}
        ]

        for msg in request.history[-10:]: 
            role = "user" if msg['role'] == "user" else "model"
            content = msg.get('content', '')
            if content:
                gemini_history.append({"role": role, "parts": [content]})
        
        chat = model.start_chat(history=gemini_history)
        response = chat.send_message(request.text)
        
        return {"reply": response.text}
    except Exception as e:
        error_msg = str(e).lower()
        # Eğer hata metninde 429 veya quota geçiyorsa, HTTP 429 durum kodu döndür
        if "429" in error_msg or "quota" in error_msg or "exhausted" in error_msg:
            return JSONResponse(status_code=429, content={"reply": "Quota Exceeded", "error": "429"})
        
        # Diğer tüm hatalar için HTTP 500 (Sunucu Hatası) döndür
        return JSONResponse(status_code=500, content={"reply": f"Sistem Hatası: {str(e)}", "error": str(e)})
    

# --- 2. GÖRSEL ZEKA ENDPOINT ---
@app.post("/vision")
async def vision_endpoint(file: UploadFile = File(...), prompt: str = Form(...), source_lang: str = Form(...), current_user: dict = Depends(verify_user)):
    try:
        contents = await file.read()
        image = Image.open(io.BytesIO(contents))
        
        full_prompt = f"{prompt}. Please explain in {source_lang}."
        
        # DÜZELTİLDİ: Stabil görsel model kullanılıyor
        model = genai.GenerativeModel(model_vision)
        response = model.generate_content([full_prompt, image])
        
        return {"reply": response.text}
    except Exception as e:
        error_msg = str(e).lower()
        # Eğer hata metninde 429 veya quota geçiyorsa, HTTP 429 durum kodu döndür
        if "429" in error_msg or "quota" in error_msg or "exhausted" in error_msg:
            return JSONResponse(status_code=429, content={"reply": "Quota Exceeded", "error": "429"})
        
        # Diğer tüm hatalar için HTTP 500 (Sunucu Hatası) döndür
        return JSONResponse(status_code=500, content={"reply": f"Sistem Hatası: {str(e)}", "error": str(e)})
    
# --- 3. AKILLI SÖZLÜK ENDPOINT ---
class DefineRequest(BaseModel):
    word: str
    source_lang: str
    learn_lang: str # YENİ: Kullanıcının o an hangi kursu okuduğunu alıyoruz

@app.post("/define")
def define_endpoint(request: DefineRequest, current_user: dict = Depends(verify_user)):
    try:
        # Gemini'den doğrudan bir JSON formatı istiyoruz ki verileri programatik olarak bölebilelim
        prompt = f"""
        You are an intelligent language dictionary.
        User's native language: {request.source_lang}
        User's current target learning language: {request.learn_lang}
        Word searched: '{request.word}'

        Tasks:
        1. Identify the language of the searched word.
        2. If the word is in the native language ({request.source_lang}), translate it into the target language ({request.learn_lang}). The 'target_word' will be this translation, and 'detected_language' will be {request.learn_lang}.
        3. If the word is NOT in the native language, translate it into {request.source_lang}. The 'target_word' will be the searched word, and 'detected_language' will be its actual language (e.g., English, Kurdî, Deutsch).
        
        Respond ONLY in valid JSON format exactly like this, nothing else:
        {{"detected_language": "LanguageName", "target_word": "WordToLearn", "definition": "MeaningInNativeLanguage"}}
        """
        
        model = genai.GenerativeModel(model_text) 
        response = model.generate_content(prompt)
        
        # Gelen metindeki olası markdown kodlarını (```json vb.) temizleyip gerçek JSON'a çeviriyoruz
        clean_text = response.text.strip().replace("```json", "").replace("```", "").strip()
        import json
        data = json.loads(clean_text)
        
        return data
        
    except Exception as e:
        error_msg = str(e).lower()
        # Eğer hata metninde 429 veya quota geçiyorsa, HTTP 429 durum kodu döndür
        if "429" in error_msg or "quota" in error_msg or "exhausted" in error_msg:
            return JSONResponse(status_code=429, content={"reply": "Quota Exceeded", "error": "429"})
        
        # Diğer tüm hatalar için HTTP 500 (Sunucu Hatası) döndür
        return JSONResponse(status_code=500, content={"reply": f"Sistem Hatası: {str(e)}", "error": str(e)})

# --- 4. CÜMLE ÇEVİRİ ENDPOINT ---
class TranslateRequest(BaseModel):
    text: str
    target_lang: str  

@app.post("/translate_sentence")
def translate_sentence_endpoint(request: TranslateRequest, current_user: dict = Depends(verify_user)):
    try:
        prompt = (
            f"Translate the following sentence into {request.target_lang}. "
            f"Provide a natural, fluent translation. No explanations, just the translation.\n\n"
            f"Sentence: {request.text}"
        )
        
        # DÜZELTİLDİ: Stabil metin modeli kullanılıyor
        model = genai.GenerativeModel(model_text)
        response = model.generate_content(prompt)
        
        return {"translation": response.text.strip()}
    except Exception as e:
        error_msg = str(e).lower()
        # Eğer hata metninde 429 veya quota geçiyorsa, HTTP 429 durum kodu döndür
        if "429" in error_msg or "quota" in error_msg or "exhausted" in error_msg:
            return JSONResponse(status_code=429, content={"reply": "Quota Exceeded", "error": "429"})
        
        # Diğer tüm hatalar için HTTP 500 (Sunucu Hatası) döndür
        return JSONResponse(status_code=500, content={"reply": f"Sistem Hatası: {str(e)}", "error": str(e)})

# --- 5. OTOMATİK BİLDİRİM TETİKLEYİCİ ENDPOINT ---
@app.get("/send_daily_reminders")
def send_daily_reminders(key: str = ""):
    # GÜVENLİK: Başkası linki bulup sürekli bildirim atmasın diye şifre koyuyoruz
    if key != "DENG_GIZLI_CRON_SIFRE_2024":
        return {"error": "Yetkisiz erişim!"}
    
    print("Kullanıcılara bildirim gönderiliyor...")
    
    success_count = 0
    users_ref = db.collection('users').stream()

    for user in users_ref:
        user_data = user.to_dict()
        token = user_data.get('fcm_token')
        name = user_data.get('display_name', 'Dostum') 
        
        # EKLENEN KISIM: Kullanıcının tercihini veritabanından çek (Varsayılan True)
        notif_daily = user_data.get('notif_daily', True)

        # GÜNCELLENEN KISIM: Hem token varsa hem de bildirim izni açıksa gönder
        if token and notif_daily:
            try:
                message = messaging.Message(
                    notification=messaging.Notification(
                        title=f"Hey {name}! Pratik Zamanı 🚀", 
                        body="Deng seni bekliyor, gel ve hemen 5 dakika pratik yapalım!"
                    ),
                    token=token, 
                )
                response = messaging.send(message)
                print(f"✅ {name} adlı kişiye bildirim gönderildi!")
                
            except Exception as e:
                print(f"❌ {name} için bildirim gönderilemedi. Hata: {e}")

# --- 6. SUNUCU UYANDIRMA (PING) ENDPOINT'İ ---
@app.get("/ping")
def ping_endpoint():
    return {"status": "Deng backend is awake and running!"}

