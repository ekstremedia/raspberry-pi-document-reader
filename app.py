"""Flask application factory for Pi Document Reader."""

from flask import Flask

import config
import db
import worker
from routes import bp


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = config.MAX_CONTENT_LENGTH
    config.STORAGE_DIR.mkdir(exist_ok=True)
    db.init_db()
    app.register_blueprint(bp)

    @app.errorhandler(413)
    def too_large(e):
        from flask import jsonify
        return jsonify({"error": "File too large — the limit is 100 MB."}), 413

    worker.start_worker()
    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
