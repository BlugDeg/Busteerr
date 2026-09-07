from app import create_app, db
from app.models import User, Setting

# Erstellt die App-Instanz
app = create_app()

# Dieser Kontext ist nützlich für das `flask shell` Kommando
@app.shell_context_processor
def make_shell_context():
    return {'db': db, 'User': User, 'Setting': Setting}

if __name__ == '__main__':
    # Nur für lokale Entwicklung, nicht für Produktion
    app.run(debug=True)