Feature: Auto-assign funds my targets the way YNAB's Underfunded button does

  Rule: It adds exactly what YNAB says each category still needs this month

    Scenario Outline: Each kind of target gets what it still needs
      Given "<category>" has a <target> target and YNAB says it needs <needed> more this month
      And it already has <assigned> assigned
      When I run auto-assign and confirm
      Then "<category>" ends up with <result> assigned

      Examples:
        | category      | target            | needed | assigned | result |
        | Groceries     | $400 weekly       | $1,600 | $0       | $1,600 |
        | Car insurance | $1,200 yearly     | $100   | $0       | $100   |
        | Phone         | $80 monthly       | $30    | $50      | $80    |
        | Vacation fund | $5,000 savings    | $0     | $0       | $0     |

  Rule: It only ever adds money

    Scenario: An amount I set by hand above the target is left alone
      Given Rent has a $1,500 target and I assigned $2,000 by hand
      When I run auto-assign and confirm
      Then Rent still has $2,000 assigned

  Rule: It skips what YNAB's button skips

    Scenario Outline: Categories that must not be funded
      Given "<category>" is underfunded by $50
      And it is <reason>
      When I run auto-assign and confirm
      Then "<category>" is not changed

      Examples:
        | category              | reason                             |
        | Gym                   | a snoozed target                   |
        | Old Hobby             | hidden                             |
        | Old Hobby             | in a hidden group                  |
        | Old Hobby             | deleted                            |
        | Inflow: Ready to Assign | marked internal by YNAB          |

    Scenario: Credit card payments are funded like YNAB does
      Given my Visa payment category is underfunded by $250
      When I run auto-assign and confirm
      Then the Visa payment category gets $250 more

  Rule: Nothing changes until I confirm

    Scenario: The preview changes nothing
      Given two categories are underfunded by $100 and $50 and Ready to Assign is $1,000
      When I run auto-assign without confirming
      Then nothing in my budget changes
      And I see both categories with their amounts, a total of $150, and Ready to Assign going from $1,000 to $850

    Scenario: Confirming applies exactly what the preview showed, to the month it showed
      Given the preview was for December 2026
      When I confirm
      Then exactly the previewed amounts are added, in December 2026

    Scenario: Running it twice never double-assigns
      Given I ran auto-assign and confirmed
      When I run it again
      Then the preview shows nothing to add

    Scenario: A change I just made in the YNAB app is respected
      Given I assigned $100 to Groceries in the YNAB app a moment ago
      When I run auto-assign
      Then the preview starts from Groceries at $100, not an older figure

  Rule: If something fails, I know exactly what happened

    Scenario: A failure partway through
      Given three categories need money
      When the second one fails to save
      Then the first is reported as assigned with its before and after amounts
      And the second is reported as failed, with the reason
      And the third is reported as not attempted
      And nothing after the failure is tried
