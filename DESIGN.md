Section 1: User story

As a healthcare quality analyst collaborating with multiple medical departments, I want to turn the department's requirements into precise and reliable definitions with the right codes, right denominator and right time window so that I can get the correct quality metric on which the department can find the cause behind anything unusual from the expected result, work on fixing it and rerun the metric to check if the quality has improved.

Acceptance Criteria 
1 - Human approved definition: Definition needs to be agreed upon by analyst and clinicians before calculating the metric
2 - No individual patient information is visible to analyst

Section 2: Design

In our app there are 2 agents, a spec agent and a SQL agent. The spec agent transforms the requirements of the quality metric from the user in a structured way comprising of a numerator, denominator and the conditions around it like the clinical codes required to be referred. It reads the schema and code lookup to help form the well-structured definition . The SQL agent receives this once approved by the analyst, and converts it to a SQL query, which has to pass through a guardrail before the app runs it on the database we have created having synthetic data of 5000 patients. The app writes traces alongside every step, which is recorded in Langfuse for evaluation. Once SQL query has finished running, rate percent and graphs are shown. User is also given the option to save the metric. The app is deployed in Google Cloud using Cloud Run, with Gemini 3.5 flash as the model being used.

Section 3: Evaluation

For evaluation we have created a set of 30 questions trying to cover every scenario user may think about using the app for. Of these 30 questions, we expected an answer for 24, refusal for 5 and app to ask for more clarification before proceeding for 1. They were of various tiers - easy, medium and hard. Easy questions covered basic SQL operations like count, medium ones covered grouping by categories while hard ones covered multiple conditions, custom time and date. We also included a question which tested the reusability of a saved metric if present. The eval results are considered correct only when the rate is within one percentage point and the denominator within 2 percent. We ran each test query for 3 times and calculated pass@1 (0.881) and pass^3 (0.821). Some errors were applying conditions which were not mentioned and assuming an age range when nothing was specified. I updated the instructions to get the score of 1 when I reran the evals. 

Section 4: Token Cost

It took about $0.035 to run a full end to end metric request. Each request required 16000 input tokens and 1700 output tokens. The saved metrics if reran cost $0 as it does not involve models. The whole eval suite cost around $3.

Section 5: Metrics

There a few tracks I would track as users increase -
1. The definitions being edited or rejected by human, which would help improve the spec agent and be perfect candidates to be included in the eval test set.
2. Cost and latency of the requests should not change regardless of the increase in the number of users.
3. Number of SQL drafts being made and being blocked by guardrail - this would show the performance of SQL agent and maintenance of the guardrail

Section 6: Risks

One thing I was unsure of, biggest problem point was the structuring of the defination and defining spec agent in a way it does not hallucinate i.e make up codes and conditions as it it can prove fatal in medical data. Adding fuzzy matching and synonyms in code check validations helped solve this. Another problem which I am currently unsure of is our pass scores on the current eval set being 1. It has probably been overfit as the tests were prepared and validated by me. Adding additional held out test sets will give a more truthful score.
