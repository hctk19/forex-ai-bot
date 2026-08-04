import json
from openai import OpenAI

from config import OPENAI_API_KEY

client = OpenAI(
    api_key=OPENAI_API_KEY
)
import json
from openai import OpenAI

from config import OPENAI_API_KEY

client = OpenAI(
    api_key=OPENAI_API_KEY
)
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

            model="gpt-4.1-mini",

            temperature=0.2,

            response_format={
                "type":"json_object"
            },

            messages=[

                {
                    "role":"system",
                    "content":SYSTEM_PROMPT
                },

                {
                    "role":"user",
                    "content":prompt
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
