from datetime import datetime

from app.extensions import db


class WayberModelVersion(db.Model):
    """Every training run of the Wayber price model, promoted or not."""
    __tablename__ = 'wayber_model_versions'

    id = db.Column(db.Integer, primary_key=True)
    version = db.Column(db.String(40), unique=True, nullable=False)  # e.g. v20261111-0815
    trained_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    train_rows = db.Column(db.Integer)
    holdout_rows = db.Column(db.Integer)
    # Median absolute % error on the holdout (recent sales the candidate never saw)
    holdout_error = db.Column(db.Float)
    list_price_error = db.Column(db.Float)  # same holdout, guessing "sells at original list price"
    # The model that was live when this one was trained, scored on the same holdout sales it hadn't seen
    compared_to = db.Column(db.String(40))
    compared_rows = db.Column(db.Integer)
    current_error = db.Column(db.Float)
    candidate_error = db.Column(db.Float)
    promoted = db.Column(db.Boolean, nullable=False, default=False)
    notes = db.Column(db.Text)


class WayberPrediction(db.Model):
    """One Wayber guess per home, made the first time we see it pending, scored once it sells.

    zestimate is Zillow's value at the same moment, so Wayber and Zillow are compared on equal terms."""
    __tablename__ = 'wayber_predictions'

    id = db.Column(db.Integer, primary_key=True)
    zpid = db.Column(db.BigInteger, unique=True, nullable=False)
    model_version = db.Column(db.String(40), nullable=False, index=True)
    predicted_price = db.Column(db.BigInteger, nullable=False)
    list_price = db.Column(db.BigInteger)  # original list price the model used
    current_price = db.Column(db.BigInteger)  # asking price when predicted (after any cuts)
    zestimate = db.Column(db.BigInteger)
    home_type = db.Column(db.String(40))
    city = db.Column(db.String(100))
    source = db.Column(db.String(20), nullable=False, default='pending')  # pending (daily sweep) or game
    predicted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    sold_price = db.Column(db.BigInteger)
    sold_at = db.Column(db.Date)
    scored_at = db.Column(db.DateTime, index=True)

    def error_pct(self, value):
        if not (value and self.sold_price):
            return None
        return abs(value - self.sold_price) / self.sold_price
