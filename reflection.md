# Reflection: Expense Claim Reviewer

## 1. Which of your results are you least sure of, and why?

I am least confident about **claims that do not clearly fit into the categories defined by the expense policy**. I tried to add a new validation using prompts, to prevent claim decisions that leave out the policy rules. However, during manual testing, I created a claim for a movie ticket (as an example), and **the application approved it**. This helped me identify the problem in the validation.

I then implemented an additional validation to improve this behavior. I am sure the code works as expected for several rules, but other categories were a challenge, and ambiguous descriptions may still produce unexpected results.

> **Lesson learned:** A successful automated test does not necessarily guarantee correct behavior in a real scenario.

I also understand how important it is to create a good prompt that includes as much context as possible. That way, it would be easier to implement those exceptions without getting stuck in a loop.

## 2. Name one thing you enforce in code that you first tried to enforce in the prompt. What happened?

At the beginning, my prompts weren't good enough for the tool, and it implemented more code than expected. I fixed those situations by writing better prompts with more context. However, I realized that **prompts by themselves were not sufficient to guarantee consistent decisions**. I implemented code for a specific process so that I would receive the expected information. After the implementation, Claude could detect and test it with the whole environment.

Another challenge was **controlling the complexity that the AI generated**. Even when I requested a limited number of test scenarios, Claude generated extensive tests and sometimes introduced workarounds for relatively small issues.

I decided to take more control over the implementation, using my experience as a data engineer and developer to guide technical decisions, implement certain components myself, and use Claude to validate them.

> **Lesson learned:** AI is a powerful development assistant, but human technical judgment remains essential.

## 3. What would you change before letting this tell employees about their claims directly?

I decided to introduce an additional security and validation layer by extending the application to support **multiple roles**.

For every submitted claim, **a human must remain in the loop** to review the information provided by the agent and authorize the final decision before it becomes visible to the employee.

I designed separate roles for **Employees**, **Finance Reviewers**, and **Administrators** to limit access to information and separate their responsibilities. The AI helps Finance Reviewers analyze claims more efficiently without replacing their judgment or authority.
