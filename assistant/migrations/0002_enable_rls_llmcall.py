"""Protect the model call table with Row-Level Security."""

from django.db import migrations

from tenancy.operations import EnableRowLevelSecurity


class Migration(migrations.Migration):
    """Enables and forces tenant isolation on assistant_llmcall."""

    dependencies = [("assistant", "0001_initial")]

    operations = [EnableRowLevelSecurity("LLMCall")]
