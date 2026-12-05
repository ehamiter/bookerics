import os

from dotenv import load_dotenv

load_dotenv()

## Personalization
BOOKMARK_NAME = os.getenv("BOOKMARK_NAME", "bookeric")

# RSS feed metadata
RSS_METADATA = {
    "id": os.getenv("RSS_ID", "https://bookerics.com/"),
    "title": os.getenv("RSS_TITLE", f"{BOOKMARK_NAME}s"),
    "description": os.getenv("RSS_DESCRIPTION", f"{BOOKMARK_NAME}s collection"),
    "author": {
        "name": os.getenv("RSS_AUTHOR_NAME", "Your Name"),
        "email": os.getenv("RSS_AUTHOR_EMAIL", "your@email.com"),
    },
    "link": os.getenv("RSS_LINK", "https://bookerics.com"),
    "logo": os.getenv("RSS_LOGO", f"{BOOKMARK_NAME}s.png"),
    "language": os.getenv("RSS_LANGUAGE", "en"),
}

### Local backups
LOCAL_BACKUP_PATH = os.getenv("LOCAL_BACKUP_PATH")

### Web hosting (SFTP) configuration
BOOKERICS_SERVER = os.getenv("BOOKERICS_SERVER")
BOOKERICS_USERNAME = os.getenv("BOOKERICS_USERNAME")
BOOKERICS_PASSWORD = os.getenv("BOOKERICS_PASSWORD")
BOOKERICS_BASE_URL = "https://bookerics.com"
BOOKERICS_FEEDS_PATH = "/media/sdc1/eddielomax/www/bookerics.com/public_html/feeds"
BOOKERICS_THUMBNAILS_PATH = (
    "/media/sdc1/eddielomax/www/bookerics.com/public_html/thumbnails"
)
BOOKERICS_INDEX_PATH = "/media/sdc1/eddielomax/www/bookerics.com/public_html/index.html"

## Giphy API service
GIPHY_API_KEY = os.getenv("GIPHY_API_KEY")

## OpenRouter
BOOKERICS_OPENROUTER_KEY = os.getenv("BOOKERICS_OPENROUTER_KEY")
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
TAG_GPT_MODEL = "google/gemini-2.5-flash-lite"

# Define the feeds directory relative to the project root
FEEDS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "feeds")

# Create the directory if it doesn't exist
os.makedirs(FEEDS_DIR, exist_ok=True)
