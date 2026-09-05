# AI Travel Agent

ผู้ช่วยวางแผนการเดินทางด้วย AI (ภาษาไทย) — แชทกับ AI เพื่อวางแผนทริป ค้นหาเที่ยวบิน/ที่พัก/รถรับส่ง เปรียบเทียบตัวเลือก และจองได้จบในที่เดียว

## ภาพรวมระบบ

- **Backend:** FastAPI + LangGraph/LangChain orchestration, สถาปัตยกรรม Two-Pass ReAct (Controller/Responder) ควบคุมการสนทนาและ workflow (วางแผน → ค้นหา → เลือก → สรุป → จอง)
- **Frontend:** React + Vite + Tailwind CSS
- **Database:** MongoDB
- **LLM:** Google Gemini (หลัก) พร้อมรองรับ Groq เป็นทางเลือก
- **ผู้ให้บริการข้อมูลการเดินทาง:** Amadeus API (เที่ยวบิน, โรงแรม, รถรับส่งสนามบิน, กิจกรรม)
- **Google Maps API:** คำนวณระยะทาง/เวลาเดินทาง และแนะนำโหมดการเดินทาง
- **การชำระเงิน:** Omise (บัตรเครดิต/PromptPay)
- **ระบบยืนยันตัวตน:** Firebase Auth + Google OAuth

> โปรเจกต์นี้มีอีกเวอร์ชันที่ใช้ [Duffel API](https://duffel.com) แทน Amadeus อยู่ที่ [ai-travel-agent-duffel](https://github.com/jissirs/ai-travel-agent-duffel)

## ฟีเจอร์หลัก

- แชทวางแผนทริปด้วยภาษาธรรมชาติ พร้อมความจำระยะยาว (ข้อมูลผู้ใช้/ครอบครัว/ความชอบ)
- วางแผนเส้นทางอัตโนมัติ รองรับหลายโหมดการเดินทาง (เครื่องบิน/รถยนต์/รถไฟ/รถบัส/เรือ) และเปลี่ยนโหมดกลางบทสนทนาได้ (REPLAN_ROUTE)
- ค้นหาและเปรียบเทียบเที่ยวบิน, โรงแรม, รถรับส่งสนามบิน, กิจกรรมแบบเรียลไทม์ผ่าน Amadeus
- ระบบจองพร้อมชำระเงิน (บัตรเครดิต/PromptPay ผ่าน Omise)
- ระบบผู้จองร่วม/สมาชิกครอบครัว (family/co-booker)
- แจ้งเตือนในแอปพร้อมลิงก์ไปยังหน้าที่เกี่ยวข้อง
- ระบบยืนยันตัวตนด้วยอีเมล/Google OAuth

## โครงสร้างโปรเจกต์

```
AITravelAgent/
├── backend/
│   ├── app/
│   │   ├── api/            # REST endpoints (chat, booking, auth, ...)
│   │   ├── core/            # Config, settings
│   │   ├── engine/          # Agent orchestration (Controller/Responder, workflow)
│   │   ├── models/          # Pydantic models
│   │   ├── orchestration/   # LangGraph workflow state machine
│   │   ├── services/        # External integrations (Amadeus, Maps, LLM, ...)
│   │   └── storage/         # MongoDB access layer
│   └── requirements.txt
└── frontend/
    ├── src/
    │   ├── pages/            # หน้าจอหลัก (chat, home, profile, ...)
    │   └── components/       # Shared UI components
    └── package.json
```

## การติดตั้งและรันโปรเจกต์

### ข้อกำหนดเบื้องต้น
- Python 3.13
- Node.js 18+
- MongoDB (รันในเครื่องหรือ MongoDB Atlas)

### Backend

```bash
cd backend
pip install -r requirements.txt
```

สร้างไฟล์ `.env` ใน `backend/` (ดูตัวอย่างตัวแปรที่ต้องตั้งค่าด้านล่าง) แล้วรัน:

```bash
py -3.13 -m uvicorn main:app --host 0.0.0.0 --port 8000
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Frontend จะรันที่ `http://localhost:5173` และเรียก backend ที่ `http://localhost:8000`

## ตัวแปรสภาพแวดล้อมหลัก (backend/.env)

```
LLM_PROVIDER=gemini
GEMINI_API_KEY=
GOOGLE_MAPS_API_KEY=

AMADEUS_SEARCH_API_KEY=
AMADEUS_SEARCH_API_SECRET=
AMADEUS_BOOKING_API_KEY=
AMADEUS_BOOKING_API_SECRET=

OMISE_SECRET_KEY=
OMISE_PUBLIC_KEY=

MONGO_URI=mongodb://localhost:27017
MONGO_DB_NAME=travel_agent

GOOGLE_CLIENT_ID=
GOOGLE_SECRET_KEY=
FIREBASE_PROJECT_ID=
FIREBASE_CREDENTIALS_PATH=./serviceAccountKey.json
```

## License

Private project — สำหรับใช้งานภายในเท่านั้น
