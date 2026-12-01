"""Card stacks: a card dropped on another one hangs under it by `parent_id`.

The page only offers a drop it will accept, but the rule lives here too: a stack
is one level deep, inside one space, and a card that already holds a stack cannot
be put under another.
"""

from app.modules.vault.models import VaultItem
from app.modules.vault.schemas import VaultItemUpdate
from app.modules.vault.sealing import VaultMoveError
from app.modules.vault.services import update_vault_item
from app.modules.vault.tests.test_vault_space_order import OrderingTestCase, run


class StackRuleTests(OrderingTestCase):
    def stack(self, card, cover):
        return run(
            update_vault_item(self.session, self.db.get(VaultItem, card), VaultItemUpdate(parent_id=cover))
        )

    def setUp(self):
        super().setUp()
        self.add_space(1)
        self.add_space(2)
        self.add_card(10, 0.0)
        self.add_card(11, 1.0)
        self.add_card(12, 2.0)

    def test_a_card_goes_under_a_cover_in_the_same_space(self):
        self.stack(11, 10)
        self.assertEqual(10, self.db.get(VaultItem, 11).parent_id)

    def test_a_card_can_be_taken_out_again(self):
        self.stack(11, 10)
        run(update_vault_item(self.session, self.db.get(VaultItem, 11), VaultItemUpdate(parent_id=None)))
        self.assertIsNone(self.db.get(VaultItem, 11).parent_id)

    def test_a_card_cannot_go_under_itself(self):
        with self.assertRaises(VaultMoveError):
            self.stack(10, 10)

    def test_a_stack_does_not_cross_spaces(self):
        self.add_card(20, 0.0, collection_id=2)
        with self.assertRaises(VaultMoveError):
            self.stack(11, 20)
        self.assertIsNone(self.db.get(VaultItem, 11).parent_id)

    def test_the_cover_cannot_itself_be_inside_a_stack(self):
        self.stack(11, 10)
        with self.assertRaises(VaultMoveError):
            self.stack(12, 11)

    def test_a_card_holding_a_stack_cannot_go_under_another(self):
        self.stack(11, 10)
        with self.assertRaises(VaultMoveError):
            self.stack(10, 12)
        self.assertIsNone(self.db.get(VaultItem, 10).parent_id)

    def test_a_missing_cover_is_refused(self):
        with self.assertRaises(VaultMoveError):
            self.stack(11, 999)

    def test_stacking_checks_the_space_the_card_is_moving_to(self):
        """Moved and stacked in one patch: the stack must be in the target space."""
        self.add_card(20, 0.0, collection_id=2)
        item = self.db.get(VaultItem, 11)
        with self.assertRaises(VaultMoveError):
            run(update_vault_item(self.session, item, VaultItemUpdate(parent_id=20, collection_id=1)))
        run(update_vault_item(self.session, item, VaultItemUpdate(parent_id=20, collection_id=2)))
        self.assertEqual(
            (20, 2), (self.db.get(VaultItem, 11).parent_id, self.db.get(VaultItem, 11).collection_id)
        )
