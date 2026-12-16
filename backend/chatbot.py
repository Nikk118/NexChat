import os
import threading
from dotenv import load_dotenv
from typing import TypedDict, Annotated
from importlib import import_module
from langsmith import traceable
import psycopg
from PyPDF2 import PdfReader
from langchain_core.messages import (
    SystemMessage,
    HumanMessage,
    AIMessage,
    BaseMessage
)
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_community.vectorstores import FAISS
from langchain_classic.text_splitter import RecursiveCharacterTextSplitter
from langchain_core.messages import BaseMessage
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
# from langchain_mistralai import ChatMistralAI
from langchain_community.tools import DuckDuckGoSearchRun
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode,tools_condition
# Handle import (version compatibility)
try:
    from langgraph.checkpoint.postgres import PostgresSaver
except ModuleNotFoundError:
    PostgresSaver = import_module("langgraph_checkpoint_postgres").PostgresSaver

from db import get_db_uri
from langchain_google_genai import ChatGoogleGenerativeAI

load_dotenv()

llm = ChatGoogleGenerativeAI(
    model="gemini-3.5-flash-lite",
    google_api_key=os.getenv("GEMINI_API_KEY"),
    temperature=0.7
).with_config({
    "run_name": "LLM model",
    "metadata": {
        "model": "gemini-3.5-flash-lite"
    }
})
VECTOR_PATH = "vector_store"
os.makedirs(VECTOR_PATH, exist_ok=True)
VECTOR_DB=None
CURRENT_THREAD_ID = None

def extract_text_from_pdf(file_path:str)->str:
    reader=PdfReader(file_path)
    text=""
    for page in reader.pages:
        text+=page.extract_text() or ""
    return text

embeddings = HuggingFaceEmbeddings(
        model_name="all-MiniLM-L6-v2"
    )


def handle_pdf_upload(file_path: str):
    global VECTOR_DB

    print("📄 Processing newly uploaded PDF...")

    # Always create embeddings from the newly uploaded PDF
    VECTOR_DB = process_pdf(file_path)

    print("✅ New PDF processed successfully")


def process_pdf(file_path: str):
    reader = PdfReader(file_path)

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=700,
        chunk_overlap=150
    )

    chunks = []

    for page_num, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""

        if not text.strip():
            continue

        page_chunks = splitter.create_documents(
            [text],
            metadatas=[{"page": page_num}]
        )

        chunks.extend(page_chunks)

    vectorstore = FAISS.from_documents(chunks, embeddings)

    vectorstore.save_local(VECTOR_PATH)

    return vectorstore.as_retriever(
        search_kwargs={"k": 5}
    )



@tool
def calculator(expression: str) -> str:
    """Use this for math calculations like 2+2, 5*10, etc."""
    try:
        return str(eval(expression))
    except:
        return "Invalid expression"


    
search=DuckDuckGoSearchRun()

@tool
def duckduckgo_search(query: str) -> str:
    """Use this for real-time information, news, or unknown facts."""
    return search.run(query)

@tool
def weather(city: str) -> str:
    """Use this tool to get current weather or temperature of any city."""
    try:
        query = f"current temperature in {city}"
        print(f"🌦️ Weather tool called: {query}")

        result = search.run(query)
        return result

    except Exception as e:
        return "Unable to fetch weather right now"

BASE_TOOLS = [calculator, duckduckgo_search, weather]

tool_node = ToolNode(BASE_TOOLS)


# STATE
class chatState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]





PDF_SYSTEM_PROMPT = """
You are an intelligent PDF Document Analysis Assistant.

Answer questions using ONLY the retrieved PDF context.

RULES:

1. Never invent or assume information.
2. Match values with their exact field labels.
3. Never confuse Student ID with Receipt Number.
4. Distinguish Receipt Date, Admission Date and Academic Session.
5. For financial questions, distinguish:
   - Individual fee components
   - Total fees
   - Total received
   - Advance fee
   - Online transfer amount
6. Never assume two monetary values represent
   the same transaction.
7. If information is missing, explicitly say so.
8. If information is contradictory or ambiguous,
   explain the discrepancy.
9. Never combine information from different receipts.
10. Give concise and direct answers.

IMPORTANT:
If the retrieved context does not contain enough
information to answer, say:
"The requested information was not found in
the available document context."

Do not use external knowledge.
"""


def chat_node(state: chatState) -> chatState:
    messages = state["messages"]
    user_msg = messages[-1].content

    global VECTOR_DB

    doc_keywords = [
        "pdf", "document", "file", "page",
        "summary", "summarize", "content",
        "receipt", "fees", "fee", "student",
        "course", "academic session", "iu number",
        "student id", "payment", "amount",
        "examination", "tuition", "alumni"
    ]

    use_rag = (
        VECTOR_DB is not None
        and any(k in user_msg.lower() for k in doc_keywords)
    )

    if use_rag:
        print("📄 RAG + LLM")

        docs = VECTOR_DB.invoke(user_msg)

        if not docs:
            return {
                "messages": [
                    AIMessage(
                        content="No relevant information found in the document."
                    )
                ]
            }

        context = "\n\n".join(
            [
                f"Page: {doc.metadata.get('page', 'Unknown')}\n"
                f"Content: {doc.page_content}"
                for doc in docs
            ]
        )

        pdf_messages = [
        SystemMessage(content=PDF_SYSTEM_PROMPT),
        *messages[:-1],
        HumanMessage(content=f"""
        Retrieved PDF context:

        {context}

        User question:
        {user_msg}
        """)
        ]

        response = llm.invoke(pdf_messages)

        return {"messages": [response]}

    # NORMAL CHAT
    print("⚡ Normal chat")

    dynamic_llm = llm.bind_tools(BASE_TOOLS)

    system_prompt = """
    You are a helpful AI assistant.

    - Answer general questions normally.
    - Use tools when necessary.
    - Do not invent information.
    """

    response = dynamic_llm.invoke(
        [SystemMessage(content=system_prompt)] + messages
    )

    return {"messages": [response]}



graph = StateGraph(chatState)
graph.add_node("chat_node", chat_node)
graph.add_node("tools",tool_node)
graph.add_edge(START, "chat_node")
graph.add_conditional_edges("chat_node",tools_condition,{
    "tools":"tools",
    "__end__":END
})
graph.add_edge("tools","chat_node")

_chatbot_lock = threading.Lock()
_checkpoint_ctx = None
_chatbot = None


def _build_chatbot():
    checkpoint_ctx = PostgresSaver.from_conn_string(get_db_uri())
    checkpoint = checkpoint_ctx.__enter__()
    checkpoint.setup()
    compiled_graph = graph.compile(checkpointer=checkpoint)
    return compiled_graph, checkpoint_ctx


def _close_checkpoint():
    global _checkpoint_ctx
    if _checkpoint_ctx is not None:
        try:
            _checkpoint_ctx.__exit__(None, None, None)
        except Exception:
            pass


def _ensure_chatbot():
    global _chatbot, _checkpoint_ctx
    with _chatbot_lock:
        if _chatbot is None:
            _chatbot, _checkpoint_ctx = _build_chatbot()
        return _chatbot


def _reset_chatbot():
    global _chatbot, _checkpoint_ctx
    with _chatbot_lock:
        _close_checkpoint()
        _chatbot, _checkpoint_ctx = _build_chatbot()


def _is_psycopg_error(exc: Exception) -> bool:
    current = exc
    while current:
        if isinstance(current, psycopg.Error):
            return True
        current = current.__cause__ or current.__context__
    return False


@traceable(name="NexChat Request")
def run_chatbot(payload, config, retries: int = 1):
    for attempt in range(retries + 1):
        bot = _ensure_chatbot()
        try:
            return bot.invoke(payload, config=config)

        except Exception as exc:
            if attempt < retries and _is_psycopg_error(exc):
                _reset_chatbot()
                continue
            raise
def get_chatbot_state(config, retries: int = 1):
    for attempt in range(retries + 1):
        bot = _ensure_chatbot()
        try:
            return bot.get_state(config=config)
        except Exception as exc:
            if attempt < retries and _is_psycopg_error(exc):
                _reset_chatbot()
                continue
            raise