Feature: Listing months returns every month in the plan

  Scenario: All months, oldest first
    Given my plan has months from March 2026 through January 2027
    When I list the months
    Then I get all 11 months, March 2026 first and January 2027 last

  Scenario: An install with the old one-month problem repairs itself
    Given the server has cached my months from before this fix
    When I list the months
    Then I get every month, with no duplicates and no blank entry
