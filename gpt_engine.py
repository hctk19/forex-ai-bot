import json
from openai import OpenAI

from config import OPENAI_API_KEY

client = OpenAI(
    api_key=OPENAI_API_KEY
)

SYSTEM_PROMPT = """
You are an institutional Forex trading analyst.

Your job is NOT to create signals.

Your job is ONLY to evaluate the signal provided.

Rules:

- Never change BUY or SELL.
- Never change SL.
- Never change TP.
- Never invent market data.
- Be objective.
- Keep explanations short.
- Return ONLY valid JSON.

JSON format:

{
  "confidence": 0,
  "summary": "",
  "strengths": [],
  "risks": []
}
"""

def analyze_signal(signal):
    
    prompt = f"""

Symbol:
{signal["symbol"]}

Direction:
{signal["direction"]}

Score:
{signal["score"]}

RR:
{signal["rr"]}

Trend:
{signal.get("regime")}

RSI:
{signal["rsi"]}

ATR:
{signal["atr_ratio"]}

News Bias:
{signal.get("news_bias",0)}

Reasons:

{chr(10).join(signal["reasons"])}

"""

    try:

        response = client.chat.completions.create(

            model="gpt-5",

            temperature=0.2,

            response_format={
                "type": "json_object"
            },

            messages=[

                {
                    "role": "system",
                    "content": SYSTEM_PROMPT
                },

                {
                    "role": "user",
                    "content": prompt
                }

            ]

        )

        return json.loads(
            response.choices[0].message.content
        )

    except Exception as e:

        return {

            "confidence":0,

            "summary":str(e),

            "strengths":[],

            "risks":[]

        }

if __name__ == "__main__":

    signal = {

        "symbol": "XAU/USD",

        "direction": "BUY",

        "score": 84,

        "rr": 2.56,

        "regime": "TREND",

        "rsi": 32,

        "atr_ratio": 0.42,

        "news_bias": 8,

        "reasons": [

            "EMA Trend",

            "Liquidity Sweep",

            "Order Block",

            "BOS"

        ]

    }

    print(
        analyze_signal(signal)
    )
