import time
import random

class SMSService:
    def __init__(self):
        # Place provider API key or scraping configuration here
        pass

    def request_number(self, country: str = "US") -> dict:
        """
        Simulates requesting a virtual phone number from an SMS provider.
        """
        random_suffix = random.randint(1000000, 9999999)
        dummy_phone = f"+1202{random_suffix}"
        order_id = f"ORD_{random.randint(10000, 99999)}"

        return {
            "status": "success",
            "phone_number": dummy_phone,
            "order_id": order_id
        }

    def check_for_otp(self, order_id: str) -> str | None:
        """
        Simulates polling the provider for an incoming SMS verification code.
        """
        if random.choice([True, False]):
            return str(random.randint(100000, 999999))
        return None