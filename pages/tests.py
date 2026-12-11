from django.test import TestCase
from .utils import style_bulletins


class BulletinStyleTests(TestCase):
	def test_styles_every_primary_bulletin(self):
		bodytext = (
			'<div class="alert alert-primary">First</div>'
			'<div class="alert alert-primary">Second</div>'
		)

		styled = style_bulletins(bodytext)

		self.assertEqual(styled.count('border-left:14px solid #00274c'), 2)

	def test_leaves_non_bulletin_alerts_unchanged(self):
		bodytext = '<div class="alert alert-secondary">Info</div>'

		self.assertEqual(style_bulletins(bodytext), bodytext)