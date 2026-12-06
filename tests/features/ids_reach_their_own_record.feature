Feature: An id can only ever reach its own record in YNAB

  Scenario Outline: An id that would reach somewhere else is refused before anything is sent
    When I ask <tool> with the <kind> "<id>"
    Then I get an error naming "<id>"
    And nothing is sent to YNAB

    Examples:
      | tool               | kind           | id                  |
      | get_account        | account_id     | ../../../user       |
      | get_transaction    | transaction_id | ../../other-plan    |
      | delete_transaction | transaction_id | ../accounts/acct-9  |
      | get_payee          | payee_id       | payee-1?include=all |
      | get_month          | month          | 2026-12-01/../..    |
      | list_accounts      | plan_id        | ..                  |
      | create_transaction | plan_id        | ../plans/other-plan |

  Scenario Outline: Ids written the way YNAB writes them still reach their record
    When I ask <tool> with the <kind> "<id>"
    Then YNAB is asked for "<path>"

    Examples:
      | tool            | kind           | id                                              | path                                                                                   |
      | list_accounts   | plan_id        | 5a959b3d-2686-4825-b331-f0248830cfe6            | /v1/plans/5a959b3d-2686-4825-b331-f0248830cfe6/accounts                                |
      | list_accounts   | plan_id        | last-used                                       | /v1/plans/last-used/accounts                                                           |
      | get_month       | month          | 2026-12-01                                      | /v1/plans/plan-household/months/2026-12-01                                             |
      | get_transaction | transaction_id | 0b8c7e4a-1111-2222-3333-444455556666_2026-12-15 | /v1/plans/plan-household/transactions/0b8c7e4a-1111-2222-3333-444455556666_2026-12-15 |
