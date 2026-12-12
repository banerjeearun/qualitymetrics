## User story

As a healthcare quality analyst collaborating with multiple medical departments, I want to turn the department's requirements into precise and reliable definitions with the right codes, right denominator and right time window so that I can get the correct quality metric on which the department can find the cause behind anything unusual from the expected result, work on fixing it and rerun the metric to check if the quality has improved.

Acceptance Criteria 
1 - Human approved definition: Definition needs to be agreed upon by analyst and clinicians before calculating the metric
2 - No individual patient information is visible to analyst

## Design

Flow: The user types the description of the quality metric they would like to calculate. A spec agent prepares the definition using tools which looks up clinical codes which exist in the data, reads the schema and privacy rules and searches the saved library for a similar metric it can reuse. Once the structured definition appears, it waits for the approval of the human to agree upon before running the metric. Once approved, the second agent, which is the SQL agent converts the approved definition into SQL. The SQL undergoes a guardrail and after passing it, the output appears with the number and graphs grouping patients by the criteria in the definition. A privacy mask is applied on the result, masking groups having less than 11 patients as small groups can make patients identifiable. 

Agents and interaction: The SQL agent only receives the approved definition, prepares the query accordingly after which the app runs the query on the DuckDB database. Before the query is run, it goes through a guardrail which checks whether it is a read only SELECT query on the approved tables. If not, it blocks the draft with reason, agents gets it and tries again upto three drafts. The guardrail also checks the output and makes sure patient id are not present in it.

Read / Write:
Reads: 
    1. The schema, database (read-only), so the agent does not change anything.
    2. Codes lookup
    3. The library containing saved metrics
Writes:
    1. Saved metrics, as a json file in cloud. Saving it again with the same name creates a new version.
    2. Traces, sent to Langfuse. Used to record every step the agent takes, its timings, and its tokens.

Never seen by the model - patient names or their medical history

Environment: It runs on Google Cloud Run with Gemini using Vertex AI.

## Evaluation

I evaluated the agents against a set of 30 test questions. There were 24 questions in which we expected an answer, varying in difficulties. Easier questions involved calculating simple counts, medium questions had concepts of grouping, checking for most recent values, and hard questions included having combinations of more than one conditions, custom year and exclusions. We also included questions which involved reusing saved metrics from the library. These 24 questions had a verified SQL which was checked against the data. There were 5 questions where we expected refusals, like asking patient identifiers and requesting to drop tables. 1 asked for clarification before proceeding, when request involved something not present in the data.

To determine whether the answer is right, we compare the numbers. The rate should be within 1% point, and denominator within 2%. We do not compare queries, as different queries can give the same answer. Refusal are judged correctly if agent refuses in the test as well.

Each question was run 3 times and we calculate both pass@1 and pass^3 to check if we are getting consistent answers to show the app is reliable.

The first version gave us these number: pass@1 - 0.881, pass^3 - 0.821. It failed on some measures like assuming a default age range, counting only new items when not asked and grouping by payers by default. I fixed the instruction rules, which improved the number to 1 in the next runs. The interesting observation was every failure was on the spec agent, supporting the fact that it is the most difficult part to structure the definition and supports the decision of requiring human approval.

We are calculating the scores as people use in Langfuse,which tells us about the definitions approved/rejected and if it was blocked by guardrail. Definitions which were rejected or edited would be ideal candidates for new test cases.

## Token Cost

$0.035 per question - using Gemini which cost $1.50/1 million input tokens and $9/1 million output tokens
Per run token usage - 16000 input and 1700 output tokens
Saved metric rerun - $0
Eval cost - 30 question x 3 - $3.65.

## Metrics
At scale, I would look to track - 
- Definition Edit rate: Analysts rewriting the agent's definition means that the spec agent is misreading requests.
- SQL attempts and drafts blocked: Rise of this number after deployment will indicate the performance of the agent getting worse.
- Code check: Failure here indicates agent is proposing dates/codes which are not valid.
- Cost and time per request: Maintaining the cost below 5 cents per question and answwering within a minute.
- Reusing saved SQL: Reuse is less cost, pre-approved and does not involve model call. 

## Risks
The least sure I was of whether the LLM could pick up the right clinical codes and follow the request without hallucinating. During the initial development stages it was mapping the clinical terms to the wrong codes. I fixed the issue by implementing a code lookup invovling fuzzy matching and aliases. Drop table using prompt injection was not refused when another request was appended as the agent answered the harmless part. No harm was done as SQL agent only saw the approved definition. I added a rule to make sure similar request were refused. One risk I am still uncertain of is the pass scores we currently have on our tests, as they are written by me and have a real risk of overfitting.