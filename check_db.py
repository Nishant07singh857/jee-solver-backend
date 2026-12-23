import sys

from dotenv import load_dotenv
from firebase_admin import firestore

from app.core.firebase_init import FirebaseConfigError, init_firebase

load_dotenv()

# 1. Firebase Initialize karein — credential sirf env se
#    (FIREBASE_SERVICE_ACCOUNT_JSON ya repo ke bahar
#    GOOGLE_APPLICATION_CREDENTIALS). Fail closed.
try:
    init_firebase()
except FirebaseConfigError as e:
    print(f"❌ Firebase configuration error: {e}")
    sys.exit(1)

db = firestore.client()

def get_counts():
    print("\n📊 --- Database Report --- 📊\n")
    
    try:
        # 1. Total Questions Count
        total_query = db.collection('questions').count()
        total_snapshot = total_query.get()
        total = total_snapshot[0][0].value
        
        print(f"✅ TOTAL QUESTIONS: {total}")
        print("-" * 30)

        # 2. Subject-wise Count
        subjects = ["Physics", "Chemistry", "Maths"]
        
        for sub in subjects:
            # Note: Subject small letters me ho sakta hai, isliye check karein
            # Hamare code me hum lowercase save kar rahe the (physics, chemistry...)
            query = db.collection('questions').where('subject', '==', sub).count()
            snap = query.get()
            count = snap[0][0].value
            print(f"📚 {sub}: {count}")
            
    except Exception as e:
        print(f"❌ Error fetching data: {e}")

if __name__ == "__main__":
    get_counts()