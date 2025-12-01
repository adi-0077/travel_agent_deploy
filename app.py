import os
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

# --- IMPORTS FROM YOUR PROJECT ---
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai.types import Content, Part
from google.adk.agents import LlmAgent
from google.adk.tools import FunctionTool

# Initialize the App
app = FastAPI()

import requests
# --- Creating a Weather Tool (Manual API Call) ---
def get_current_weather(city: str) -> str:
    """
    Retrieves the current weather and temperature for a specified city. 
    Use this tool when the user asks about the weather in a destination city.
    Args:
        city (str): The name of the city (e.g., "Paris", "Tokyo").
    Returns:
        str: A JSON string containing the weather details or an error message.
    """
    # Replace with your actual key or use os.environ
    OPENWEATHER_KEY = "OPENWEATHER_API_KEY"
    if OPENWEATHER_KEY == "OPENWEATHER_API_KEY":
        return f'{{"city": "{city}", "temp": 22, "condition": "sunny", "note": "Using mock data."}}'

    # Example API Call Structure (requires proper key setup)
    url = f"http://api.openweathermap.org/data/2.5/weather?q={city}&appid={OPENWEATHER_KEY}&units=metric"
    try:
        response = requests.get(url, timeout=5)
        response.raise_for_status() # Raises an exception for bad status codes
        data = response.json()
        temp = data['main']['temp']
        condition = data['weather'][0]['description']
        return f'{{"city": "{city}", "temp": {temp}, "condition": "{condition}"}}'
    except Exception as e:
        return f'{{"error": "Failed to retrieve weather data: {str(e)}"}}'

# ---- Setting up Amadeus Client ---
# It automatically handles the authentication token exchange
def get_amadeus_client():
    try:
        api_key = os.environ.get("AMADEUS_API_KEY")
        api_secret = os.environ.get("AMADEUS_API_SECRET")
        if not api_key or not api_secret:
            return None
        return Client(client_id=api_key, client_secret=api_secret)
    except Exception as e:
        print(f"Amadeus Client Error: {e}")
        return None

# --- Creating the Flight Search Function ---
def search_flights(origin: str, destination: str, outbound_date: str, return_date: str) -> str:
    """
    Searches for real flight offers using Amadeus API.
    Args:
        origin (str): IATA code for origin city (e.g., "NYC", "LON", "DEL").
        destination (str): IATA code for destination (e.g., "PAR", "DXB").
        departure_date (str): Date in YYYY-MM-DD format (e.g., "2025-05-01").
    """
    # 🟢 LOG ENTRY: Log the exact inputs received by the tool
    log.info(f"Tool called: Searching R/T flights. {origin} -> {destination}. Outbound: {outbound_date}, Return: {return_date}")
    
    client = get_amadeus_client()
    
    # Fallback to mock if keys are missing (prevents crashes)
    if not client:
        # 🟠 LOG ENTRY: Log when the fallback is triggered
        log.warning("Amadeus API client is NOT initialized. Falling back to mock data.")
        return "Error: Amadeus API keys not found. Using Mock: Flight found for $450."

    try:
        # 🟢 LOG ENTRY: Indicate the real API call is starting
        log.info("Initiating REAL Amadeus API call for flight offers.")
    # REAL API CALL
        response = client.shopping.flight_offers_search.get(
            originLocationCode=origin,
            destinationLocationCode=destination,
            departureDate=departure_date,
            adults=1,
            max=3 # Limit to top 3 cheapest flights to save tokens
        )
        
        # Parse the complex JSON response
        offers = response.data
        if not offers:
            return f"No flights found from {origin} to {destination} on {departure_date}."
            
        # 🟢 LOG ENTRY: Log the number of successful results
        log.info(f"Successfully retrieved {len(offers)} flight offers.")
        
        results = []
        for offer in offers:
            price = offer['price']['total']
            currency = offer['price']['currency']
            # Extract airline from the first segment
            airline = offer['itineraries'][0]['segments'][0]['carrierCode']
            results.append(f"- Flight via {airline}: {price} {currency}")

        # 🟢 LOG ENTRY: Log the final, simplified string being returned to the LLM
        log.debug(f"Returning simplified flight results to Planner Agent: {results[0]}")

        return "\n".join(results)

    except ResponseError as error:
        # 🔴 LOG ENTRY: Critical failure from the API
        log.error(f"Amadeus API Response Error (Code {error.response.status_code}): {error}")
        return f"Amadeus API Error: {error}"
    
    except Exception as e:
        # 🔴 LOG ENTRY: Catch all unexpected errors
        log.critical(f"UNEXPECTED ERROR in search_flights: {str(e)}", exc_info=True)
        return f"Unexpected Error: {str(e)}"

# Wrap the functions into ADK FunctionTools
weather_tool = FunctionTool(get_current_weather)
flight_tool = FunctionTool(search_flights)

# --- Planner Agent (Corrected for Amadeus IATA Codes) ---
planner_agent = LlmAgent(
    name="PlannerAgent",
    model="gemini-2.0-flash-001",
    instruction="""
    You are a Senior Travel Planner. Your goal is to create a complete, detailed, and ready-to-book 3-day itinerary.

    1. GATHER DATA: Receive the destination, origin, and travel dates from the user.
    
    2. REQUIRED TOOL USE: 
        a. Use 'weather_tool' to check the forecast.
        b. CRITICAL STEP: Before calling 'search_flights', you MUST first convert the Origin and Destination city names into their standard 3-letter IATA airport codes (e.g., London -> LHR, Paris -> CDG).
        c. Use 'search_flights' with the IATA codes and dates.
    
    3. FINAL OUTPUT CREATION:
        a. You MUST integrate the exact **flight price** and **weather conditions** into the final plan.
        b. Generate a detailed, day-by-day itinerary based on the weather and flight info.
        c. Include popular tourist recommendations and local dining suggestions
    """,
    tools=[weather_tool, flight_tool] # Assuming flight_tool wraps the Amadeus code
)

# ---  Creating The Reviewer Agent (The Quality Control) ---
reviewer_agent = LlmAgent(
    name="ReviewerAgent",
    model="gemini-2.0-flash-001",
    instruction="""
    You are a Strict Travel Critic.
    1. Review the itinerary provided by the Planner Agent.
    2. Check for LOGIC ERRORS (e.g., "Dinner is planned for 3 PM").
    3. Check for MISSING INFO (e.g., "Did they check the weather? Is the flight price included?").
    4. If the plan is good, output: "FINAL PLAN APPROVED: [Summary of Plan]"
    5. If the plan is bad, output: "REJECTED: [Specific feedback]"
    """,
    tools=[] # Reviewer needs no tools, just its brain
)

# --- Creating The Sequential Workflow ---
planning_workflow = SequentialAgent(
    name="PlanningWorkflow",
    description="A workflow that plans a trip and then reviews it for errors.",
    # This list defines the order of execution
    sub_agents=[planner_agent, reviewer_agent] 
)

import asyncio
from google.genai.types import Content, Part

# ---  Define globals ---
APP_NAME = "TravelPlannerApp"
USER_ID = "local_user"
session_service = InMemorySessionService()

# --- Define the tool function as ASYNC ---
async def call_planning_workflow(user_request: str) -> str:  # ← Made async
    """
    Triggers the planning team (Planner + Reviewer).
    """
    # LOG ENTRY: Start of the nested workflow
    log.info(f"Tool: Planning Workflow started. Request: '{user_request[:50]}...'")
    
    print(f" [Tool Triggered] Starting Planning Workflow for: {user_request[:30]}...")

    sub_runner = Runner(
        agent=planning_workflow,
        app_name=APP_NAME,
        session_service=session_service
    )
    
    sub_session_id = f"sub_task_{hash(user_request)}"
    # Use await instead of asyncio.run (already in async context!)
    await session_service.create_session(
        session_id=sub_session_id,
        user_id=USER_ID,
        app_name=APP_NAME
    )

    sub_input = Content(role="user", parts=[Part(text=user_request)])
    
    # Use run_async instead of run (since we're in async context)
    events = sub_runner.run_async(
        user_id=USER_ID,
        session_id=sub_session_id,
        new_message=sub_input
    )
    
    result_text = ""
    async for event in events:  # ← Use async for
        if event.content and event.content.parts:
            for part in event.content.parts:
                if hasattr(part, 'text') and part.text:
                    result_text += part.text
            
    print(f"[Tool Complete] Plan generated.")
    
    # LOG ENTRY: End of the nested workflow
    log.info("Tool: Planning Workflow successfully executed the Sequential Agent.")
    return result_text

# --- Create orchestrator ---
orchestrator = LlmAgent(
    name="Orchestrator",
    model="gemini-2.0-flash-001",
    instruction="""
    You are the Head Concierge.
    1. Greeting: Welcome the user.
    2. Analysis: If the user wants a trip plan, use the 'call_planning_workflow' tool.
    3. Output: Present the final approved plan to the user clearly.
    """,
    tools=[FunctionTool(call_planning_workflow)]
)

# --- Create main runner ---
main_runner = Runner(
    agent=orchestrator,
    app_name=APP_NAME,
    session_service=session_service
)

print("Setup complete!")
    


# Define global services
session_service = InMemorySessionService()
APP_NAME = "TravelPlannerApp"

# Initialize the Runner
main_runner = Runner(
    agent=orchestrator, # Ensure 'orchestrator' is defined above
    app_name=APP_NAME,
    session_service=session_service
)

# Define the input format for the web request
class QueryRequest(BaseModel):
    query: str
    user_id: str = "default_user"

@app.get("/")
def home():
    return {"status": "Agent is Online"}

@app.post("/chat")
async def chat_endpoint(request: QueryRequest):
    """This is the door the internet will knock on."""
    try:
        # 1. Create a session
        session_id = f"sess_{hash(request.query)}"
        await session_service.create_session(
            session_id=session_id,
            user_id=request.user_id,
            app_name=APP_NAME
        )

        # 2. Prepare Input
        user_input = Content(parts=[Part(text=request.query)])

        # 3. Run Agent
        response_generator = main_runner.run_async(
            user_id=request.user_id,
            session_id=session_id,
            new_message=user_input
        )

        # 4. Collect the streaming response into one text block
        final_text = ""
        async for event in response_generator:
            if hasattr(event, 'content') and event.content:
                 if hasattr(event.content, 'parts'):
                    for part in event.content.parts:
                        if hasattr(part, 'text') and part.text:
                            final_text += part.text
        
        return {"response": final_text}

    except Exception as e:
        return {"error": str(e)}

if __name__ == "__main__":
    # This helps it run locally for testing
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))