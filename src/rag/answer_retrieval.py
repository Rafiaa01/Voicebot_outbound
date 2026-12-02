from dotenv import load_dotenv
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_openai import ChatOpenAI

from src.prompt.system_prompt import SYSTEM_PROMPT

load_dotenv()

# Short spoken answers: fewer tokens to generate and less audio to synthesize.
llm = ChatOpenAI(model="gpt-4.1-nano-2025-04-14", temperature=0, streaming=True, max_tokens=200)



prompt = ChatPromptTemplate.from_messages(
    [
        ("system", SYSTEM_PROMPT),
        MessagesPlaceholder("history", optional=True),
        ("human", "{question}"),
    ]
)


def format_docs(documents):
    return "\n\n".join(
        f"Source: {doc.metadata.get('source')}\n"
        f"Page: {doc.metadata.get('page_number')}\n"
        f"Content: {doc.page_content}"
        for doc in documents
    )


def create_rag_chain():
    rag_chain = prompt | llm | StrOutputParser()
    return rag_chain