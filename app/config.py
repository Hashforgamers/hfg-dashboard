import os

class Config:
    APP_ENV = os.getenv("APP_ENV", os.getenv("FLASK_ENV", "development")).lower()
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
    JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "Hash@2025")
    DEBUG = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    CAFE_CHECKOUT_URL = os.getenv("CAFE_CHECKOUT_URL", "")
    CAFE_RECONCILER_ENABLED = os.getenv("CAFE_RECONCILER_ENABLED", "true").lower() == "true"
    # Hash Console Lock (Smart TV). All optional; defaults shown.
    CONSOLE_TV_PAIRING_TTL_SECONDS = int(os.getenv("CONSOLE_TV_PAIRING_TTL_SECONDS", "300"))
    CONSOLE_TV_CLAIM_WINDOW_SECONDS = int(os.getenv("CONSOLE_TV_CLAIM_WINDOW_SECONDS", "120"))
    CONSOLE_TV_COMMAND_TTL_SECONDS = int(os.getenv("CONSOLE_TV_COMMAND_TTL_SECONDS", "60"))
    CONSOLE_TV_HEARTBEAT_SECONDS = int(os.getenv("CONSOLE_TV_HEARTBEAT_SECONDS", "15"))
    CONSOLE_TV_OFFLINE_AFTER_SECONDS = int(os.getenv("CONSOLE_TV_OFFLINE_AFTER_SECONDS", "45"))
    # PS TV app release offered to cafes (dashboard "Get the TV app") and to TVs (UPDATE_APP).
    CONSOLE_TV_APP_VERSION = os.getenv("CONSOLE_TV_APP_VERSION", "")
    CONSOLE_TV_APP_MIN_VERSION = os.getenv("CONSOLE_TV_APP_MIN_VERSION", "")
    CONSOLE_TV_APK_URL = os.getenv("CONSOLE_TV_APK_URL", "")
    CONSOLE_TV_APK_SHA256 = os.getenv("CONSOLE_TV_APK_SHA256", "")
    CONSOLE_TV_PACKAGE = os.getenv("CONSOLE_TV_PACKAGE", "com.hashforgamers.pstv")
    # Public website behind the TV's "book again" and tournament links.
    HASH_WEBSITE_URL = os.getenv("HASH_WEBSITE_URL", "https://www.hashforgamers.com")
    MAIL_SERVER = os.getenv('MAIL_SERVER', '')
    MAIL_PORT = int(os.getenv('MAIL_PORT', '587'))
    MAIL_USE_TLS = os.getenv('MAIL_USE_TLS', 'true').lower() == 'true'
    MAIL_USE_SSL = os.getenv('MAIL_USE_SSL', 'false').lower() == 'true'
    MAIL_USERNAME = os.getenv('MAIL_USERNAME')
    MAIL_PASSWORD = os.getenv('MAIL_PASSWORD')
    MAIL_DEFAULT_SENDER = os.getenv('MAIL_DEFAULT_SENDER', '')
    RBAC_ENFORCEMENT = os.getenv("RBAC_ENFORCEMENT", "false").lower() == "true"

    SQLALCHEMY_DATABASE_URI = os.getenv(
        "DATABASE_URI",
        "postgresql://postgres:postgres@db:5432/vendor_db"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Add safe engine options for Neon
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": int(os.getenv("DB_POOL_RECYCLE_SEC", "1800")),
        "pool_size": int(os.getenv("DB_POOL_SIZE", "10")),
        "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "20")),
        "pool_timeout": int(os.getenv("DB_POOL_TIMEOUT_SEC", "30")),
    }
    SQLALCHEMY_ECHO = os.getenv("SQLALCHEMY_ECHO", "false").lower() == "true"

    # Cloudinary
    CLOUDINARY_CLOUD_NAME = os.getenv('CLOUDINARY_CLOUD_NAME')
    CLOUDINARY_API_KEY = os.getenv('CLOUDINARY_API_KEY')
    CLOUDINARY_API_SECRET = os.getenv('CLOUDINARY_API_SECRET')

    # Menu item photo suggestions. Without the Pixabay key only packaged products get photos.
    PIXABAY_API_KEY = os.getenv('PIXABAY_API_KEY')
    OPEN_FOOD_FACTS_USER_AGENT = os.getenv('OPEN_FOOD_FACTS_USER_AGENT', '')

    KIOSK_WS_URL = os.getenv("KIOSK_WS_URL", "")
    KIOSK_EXPIRY_ENABLED = os.getenv("KIOSK_EXPIRY_ENABLED", "true").lower() == "true"

    # Booking bridge
    BOOKING_SOCKET_URL = os.getenv("BOOKING_SOCKET_URL", "wss://hfg-booking-hmnx.onrender.com")
    BOOKING_BRIDGE_NAMESPACE = os.getenv("BOOKING_BRIDGE_NAMESPACE") 
    
    RAZORPAY_KEY_ID = os.getenv('RAZORPAY_KEY_ID')
    RAZORPAY_KEY_SECRET = os.getenv('RAZORPAY_KEY_SECRET')
    
     # 🆕 Development Mode Settings
    SUBSCRIPTION_DEV_MODE = os.getenv('SUBSCRIPTION_DEV_MODE', 'false').lower() == 'true'
    SUBSCRIPTION_TEST_PRICE = float(os.getenv("SUBSCRIPTION_TEST_PRICE", "1"))
    SUBSCRIPTION_TEST_DURATION_DAYS = int(os.getenv("SUBSCRIPTION_TEST_DURATION_DAYS", "1"))
    ENABLE_DEBUG_SUBSCRIPTION_ENDPOINTS = os.getenv("ENABLE_DEBUG_SUBSCRIPTION_ENDPOINTS", "false").lower() == "true"

    CORS_ALLOWED_ORIGINS = os.getenv("CORS_ALLOWED_ORIGINS", "*")
    TRUST_PROXY = os.getenv("TRUST_PROXY", "true").lower() in ("true", "1", "t", "yes", "y")
    API_ENABLE_TIMING_HEADERS = os.getenv("API_ENABLE_TIMING_HEADERS", "true").lower() in ("true", "1", "t", "yes", "y")
    API_SLOW_REQUEST_MS = int(os.getenv("API_SLOW_REQUEST_MS", "120") or 120)
    API_DEFAULT_CACHE_CONTROL = os.getenv("API_DEFAULT_CACHE_CONTROL", "no-store")
    # Gamer-app push (same service account as hfg-user-onboard): file path or the JSON itself.
    FIREBASE_KEY = os.getenv("FIREBASE_KEY")
