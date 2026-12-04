Feature: "Current" always means the month on the user's own clock

  Scenario Outline: The last evening of the month still counts as that month
    Given it is 11 PM on November 30, 2026 on my computer, which is already December in UTC
    When I ask <tool> for the current month
    Then it uses November 2026

    Examples:
      | tool                                 |
      | get_month                            |
      | get_money_flow                       |
      | get_spending_by_category             |
      | get_money_movements_for_month        |
      | get_money_movement_groups_for_month  |
      | get_transactions_by_month            |
      | get_category_for_month               |
      | update_category_for_month            |
      | auto_assign_monthly_targets          |

  Scenario: A month I name is used exactly as given
    When I ask for March 2026
    Then March 2026 is used, whatever today's date is

  Scenario: Money moved this month is listed
    Given I moved money between categories this month
    When I ask for the current month's money movements
    Then those movements are listed
